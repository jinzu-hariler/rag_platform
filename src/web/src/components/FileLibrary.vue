<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Folder, FolderOpened, Document, ArrowRight, Upload, Delete, RefreshLeft } from '@element-plus/icons-vue'
import LibraryVersionPanel from './LibraryVersionPanel.vue'
import MediaPackageLibrary from './MediaPackageLibrary.vue'
import { apiFetch, apiUrl } from '../api.js'

const emit = defineEmits(['edit', 'new-version', 'changed', 'import', 'scan'])
const folders = [{ key: '', label: '全部文件' }, { key: 'media', label: '媒体文档' }, { key: 'media_packages', label: '媒体包管理' }, { key: 'knowledge_base', label: '知识库原文' }]
function readQuery() {
  const q = new URLSearchParams(location.search), page = Number(q.get('library_page'))
  return { kind: folders.some(f => f.key === q.get('library_kind')) ? q.get('library_kind') : '', deleted: q.get('library_deleted') === 'true', trash: q.get('library_trash') === 'media_packages' ? 'media_packages' : 'files', search: q.get('library_q') || '', health: q.get('library_health') || '', created_from: q.get('library_from') || '', created_to: q.get('library_to') || '', page: Number.isSafeInteger(page) && page > 0 ? page : 1 }
}
const filters = reactive(readQuery())
const result = ref({ items: [], total: 0 }), busy = ref(false), error = ref('')
const selected = ref(null), versionId = ref(''), opened = ref(false), restoring = ref(false)
const changing = ref('')
const approving = ref('')
const healthLabels = { extraction_failed: '解析失败', normal: '正常', active: '待检查', processed: '已确认', pending_review: '待复核', unscanned: '待扫描', ready: '门禁通过', healthy: '正常', scan_error: '扫描失败', duplicate: '重复', pending_delete: '待删除', conflict: '冲突', superseded: '已被更替', succeeded: '扫描完成' }
function healthLabel(value) { return healthLabels[value] || value || '待检查' }
const packages = ref(null)
const packagesView = computed(() => filters.deleted ? filters.trash === 'media_packages' : filters.kind === 'media_packages')
const category = computed(() => filters.deleted ? '回收站' : folders.find(f => f.key === filters.kind)?.label || '全部文件')
const version = computed(() => selected.value?.versions.find(v => v.version_id === versionId.value))
let sequence = 0
async function request(path, options) {
  const response = await apiFetch(path, { cache: 'no-store', ...options })
  const data = await response.json()
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `请求失败（${response.status}）`)
  return data
}
function remember() {
  const url = new URL(location.href)
  const values = { library_kind: filters.kind, library_deleted: filters.deleted ? 'true' : '', library_trash: filters.deleted ? filters.trash : '', library_q: filters.search, library_health: filters.health, library_from: filters.created_from, library_to: filters.created_to, library_page: filters.page > 1 ? filters.page : '', library_doc: opened.value ? selected.value?.id : '', library_version: opened.value ? versionId.value : '' }
  for (const [key, value] of Object.entries(values)) { if (value) url.searchParams.set(key, value); else url.searchParams.delete(key) }
  history.replaceState(null, '', url)
}
async function reload(reset = false) {
  if (reset) filters.page = 1
  if (packagesView.value) {
    sequence++; busy.value = false
    const query = new URLSearchParams(location.search), target = query.get('library_doc')
    await packages.value?.reload()
    if (!filters.deleted && !opened.value && target?.startsWith('media:') && query.get('library_version')) {
      await openPackage({ document_id: target.slice(6), version_id: query.get('library_version') })
    } else remember()
    return
  }
  const token = ++sequence
  busy.value = true; error.value = ''
  try {
    const params = { ...filters, page_size: 15 }
    if (filters.created_from) params.created_from = new Date(`${filters.created_from}T00:00:00`).toISOString()
    if (filters.created_to) { const end = new Date(`${filters.created_to}T00:00:00`); end.setDate(end.getDate() + 1); params.created_to = end.toISOString() }
    const data = await request(`/api/files?${new URLSearchParams(params)}`)
    if (token !== sequence) return
    if (!data.items.length && filters.page > 1) { filters.page = Math.max(1, Math.ceil(data.total / 15)); return reload() }
    result.value = data
    const q = new URLSearchParams(location.search)
    const target = selected.value?.id || q.get('library_doc')
    const found = data.items.find(item => item.id === target)
    if (found && !filters.deleted) {
      selected.value = found
      const oldVersion = versionId.value || q.get('library_version')
      versionId.value = found.versions.some(v => v.version_id === oldVersion) ? oldVersion : found.current.version_id
      opened.value = true
    } else { opened.value = false; selected.value = null; versionId.value = '' }
    remember()
  } catch (err) { if (token === sequence) error.value = err.message }
  finally { if (token === sequence) busy.value = false }
}
function open(group) { if (group.deleted) return; selected.value = group; versionId.value = group.current.version_id; opened.value = true; remember() }
function chooseVersion(id) { versionId.value = id; remember() }
async function openPackage(item) {
  try {
    const data = await request(`/api/files?${new URLSearchParams({ kind: 'media', search: item.document_id, page_size: 100 })}`)
    const group = data.items.find(g => g.document_id === item.document_id)
    if (!group || !group.versions.some(v => v.version_id === item.version_id)) {
      closeDrawer(); await packages.value?.reload()
      ElMessage.warning('该版本状态已变化，已更新列表；移除的包请在回收站查看')
      return
    }
    selected.value = group; versionId.value = item.version_id; opened.value = true; remember()
  } catch (err) { ElMessage.error(err.message) }
}
function folder(key, deleted = false) { filters.kind = key; filters.deleted = deleted; selected.value = null; versionId.value = ''; opened.value = false; remember(); reload(true) }
function clearFilters() { Object.assign(filters, { search: '', health: '', created_from: '', created_to: '' }); reload(true) }
async function approve(group) {
  if (approving.value) return
  approving.value = group.id
  try {
    await ElMessageBox.confirm('请核对当前版本原文、历史差异和冲突证据。确认后，此媒体版本将对下游生效。', '确认当前媒体版本', { confirmButtonText: '确认此版', cancelButtonText: '取消', type: 'warning' })
    await request(`/api/files/media/${encodeURIComponent(group.document_id)}/${encodeURIComponent(group.current.version_id)}/approve`, { method: 'POST' })
    await reload(); emit('changed'); ElMessage.success('已确认当前媒体版本')
  } catch (err) { if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message) }
  finally { approving.value = '' }
}
function chooseTrash(value) { filters.trash = value; selected.value = null; opened.value = false; remember(); reload(true) }
function packageChanged() { closeDrawer(); emit('changed') }
function stamp(value) { return value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '未知时间' }
function published(group) {
  const item = group.versions.find(v => v.version_id === group.published_version_id)
  return item ? `发布记录 v${item.version_number}` : group.published_version_id ? '历史发布记录' : '尚未发布'
}
async function rollback() {
  const group = selected.value, old = version.value
  try {
    await ElMessageBox.confirm(`从 v${old.version_number} 创建一个新版本；历史不覆盖，新版本需重新检查后才能发布。`, '恢复历史版本', { confirmButtonText: '恢复为新版本', cancelButtonText: '取消' })
    const path = group.kind === 'media' ? `/api/docflow/documents/${encodeURIComponent(group.document_id)}/rollback` : `/api/documents/${encodeURIComponent(group.document_id)}/rollback`
    await request(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(group.kind === 'media' ? { target_version_id: old.version_id } : { version: old.version_number }) })
    versionId.value = ''; const url = new URL(location.href); url.searchParams.delete('library_version'); history.replaceState(null, '', url)
    await reload(); emit('changed'); ElMessage.success('已创建恢复版本，原发布版本保持不变')
  } catch (err) { if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message) }
  finally { restoring.value = false }
}
async function changeDeletion(group, restore = false) {
  if (changing.value) return
  changing.value = group.id
  try {
    const retention = group.kind === 'media' ? '媒体文件保留 15 天，期间可从回收站恢复。平台会立即撤回该文件的媒体交付入口。' : `知识原文按现有策略保留 ${group.retention_days} 天，期间可恢复；后续知识库同步会撤回该文件的云端索引。`
    const message = restore ? `恢复“${group.title}”及保留的历史版本？不会新增版本，也不会自动恢复发布，仍需重新检查。` : `将“${group.title}”整份文件及其历史版本移入回收站？不是只删除当前查看的一个版本。${retention}TOS 对象不会立即删除。`
    await ElMessageBox.confirm(message, restore ? '恢复文件' : '删除整份文件', { type: 'warning', confirmButtonText: restore ? '确认恢复' : '移入回收站', cancelButtonText: '取消' })
    const path = `/api/library/${group.kind}/${encodeURIComponent(group.document_id)}${restore ? '/restore' : ''}?${new URLSearchParams({ expected_version_id: group.current.version_id })}`
    await request(path, { method: restore ? 'POST' : 'DELETE' })
    if (selected.value?.id === group.id) closeDrawer()
    await reload(); emit('changed')
    ElMessage.success(restore ? '文件及原版本已恢复，请重新检查后发布' : '整份文件已移入回收站')
  } catch (err) { if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message || '操作失败') }
  finally { changing.value = '' }
}
function restoreQuery() { Object.assign(filters, readQuery()); selected.value = null; versionId.value = ''; reload() }
function closeDrawer() { opened.value = false; selected.value = null; versionId.value = ''; remember() }
defineExpose({ reload })
onMounted(() => { reload(); addEventListener('popstate', restoreQuery) })
onUnmounted(() => { sequence++; removeEventListener('popstate', restoreQuery) })
</script>

<template>
  <section class="file-library">
    <aside class="library-folders" aria-label="文件分类目录">
      <div class="folder-heading">文件目录</div>
      <button v-for="item in folders" :key="item.key" :class="{ chosen: !filters.deleted && filters.kind === item.key, nested: item.key }" @click="folder(item.key)">
        <el-icon><FolderOpened v-if="!filters.deleted && filters.kind === item.key" /><Folder v-else /></el-icon><span>{{ item.label }}</span>
      </button>
      <button :class="{ chosen: filters.deleted }" @click="folder('', true)"><el-icon><Delete /></el-icon><span>回收站</span></button>
      <div class="folder-note"><b>按文件管理，不按桶路径找文件</b><p>一个文件对应多份不可变版本，原件、正文和发布副本在版本详情中关联。</p></div>
    </aside>
    <div class="library-main">
      <header class="library-toolbar">
        <div class="library-breadcrumb"><span>文件库</span><el-icon><ArrowRight /></el-icon><b>{{ category }}</b></div>
        <div class="library-tools"><el-button @click="reload()">刷新</el-button><el-button type="primary" @click="emit('import')"><el-icon><Upload /></el-icon>录入文件</el-button></div>
      </header>
      <el-radio-group v-if="filters.deleted" class="library-trash-tabs" :model-value="filters.trash" @update:model-value="chooseTrash"><el-radio-button value="files">已删除文件</el-radio-button><el-radio-button value="media_packages">媒体包回收站</el-radio-button></el-radio-group>
      <MediaPackageLibrary v-if="packagesView" :key="filters.deleted ? 'trash' : 'active'" ref="packages" :deleted="filters.deleted" @open="openPackage" @changed="packageChanged" />
      <template v-else>
      <form class="library-search" @submit.prevent="reload(true)">
        <el-input v-model="filters.search" clearable aria-label="搜索文件库" placeholder="搜索文件名称 / ID" @clear="reload(true)" />
        <el-select v-model="filters.health" clearable aria-label="文件健康状态" placeholder="全部健康状态"><el-option v-for="value in ['normal', 'processed', 'pending_review', 'unscanned', 'scan_error', 'extraction_failed', 'duplicate', 'conflict', 'superseded']" :key="value" :value="value" :label="healthLabel(value)" /></el-select>
        <el-date-picker v-model="filters.created_from" value-format="YYYY-MM-DD" placeholder="录入起始日期" aria-label="录入起始日期" /><el-date-picker v-model="filters.created_to" value-format="YYYY-MM-DD" placeholder="录入截止日期" aria-label="录入截止日期" />
        <el-button native-type="submit" type="primary" plain>筛选</el-button><el-button @click="clearFilters">重置</el-button>
        <span>{{ result.total }} 个文件 · 最近录入优先</span>
      </form>
      <el-alert v-if="filters.deleted" class="library-trash-note" title="回收站保留完整文件及版本关系" description="知识原文按配置保留（默认 30 天），媒体文件保留 15 天。恢复不新增版本，须重新检查后发布；TOS 对象和云端索引不等于本页可见状态。" type="info" show-icon :closable="false" />
      <el-alert v-if="error" :title="error" type="error" show-icon :closable="false"><el-button text @click="reload()">重试</el-button></el-alert>
      <el-table v-loading="busy" :data="result.items" row-key="id" class="library-table" :empty-text="filters.deleted ? '回收站为空' : '此目录暂无文件，请先录入媒体文档或知识库原文'" @row-dblclick="open">
        <el-table-column label="名称" min-width="290"><template #default="{ row }"><button class="library-filename" :disabled="row.deleted" @click="open(row)"><span class="library-file-icon" :class="row.kind"><el-icon><Document /></el-icon></span><span><b>{{ row.title }}</b><small>{{ row.kind === 'media' ? '媒体文档' : '知识库原文' }}<template v-if="row.deleted"> · 已移入回收站</template></small></span></button></template></el-table-column>
        <el-table-column label="版本" width="155"><template #default="{ row }"><b>v{{ row.current.version_number }}</b><small class="library-cell-sub">{{ row.versions.length }} 条历史<span v-if="row.distinct_content_count != null"> · {{ row.distinct_content_count }} 种内容</span></small></template></el-table-column>
        <el-table-column label="健康状态" width="125"><template #default="{ row }"><el-tag :type="['pending_review', 'scan_error', 'conflict', 'extraction_failed'].includes(row.health) ? 'warning' : 'info'" effect="plain">{{ healthLabel(row.health) }}</el-tag></template></el-table-column>
        <el-table-column label="发布状态（台账）" min-width="155"><template #default="{ row }"><el-tag :type="row.deleted ? 'warning' : row.published_version_id ? 'success' : 'info'" effect="plain">{{ row.deleted ? '已删除 · 非发布确认' : published(row) }}</el-tag><small v-if="row.deleted" class="library-cell-sub">云端状态需在同步页核对</small><small v-else-if="row.published_version_id && row.published_version_id !== row.current.version_id" class="library-cell-sub">新录入尚未替换旧发布</small></template></el-table-column>
        <el-table-column label="最近录入" min-width="180"><template #default="{ row }">{{ stamp(row.created_at) }}</template></el-table-column>
        <el-table-column label="操作" width="280" fixed="right"><template #default="{ row }"><div class="library-row-actions"><el-button v-if="row.deleted" link type="primary" :loading="changing === row.id" :disabled="!!changing && changing !== row.id" @click.stop="changeDeletion(row, true)"><el-icon><RefreshLeft /></el-icon>恢复文件</el-button><template v-else><el-button link type="primary" @click.stop="open(row)">打开</el-button><el-button v-if="row.current.archive_url" link type="primary" tag="a" :href="apiUrl(row.current.archive_url)">{{ row.kind === 'media' ? '下载媒体包' : '下载正文' }}</el-button><el-button v-if="row.kind === 'knowledge_base'" link @click.stop="emit('scan', row.current.knowledge_document)">扫描</el-button><el-button v-if="row.kind === 'media' && row.health === 'pending_review'" link type="success" :loading="approving === row.id" @click.stop="approve(row)">确认此版</el-button><el-button link type="danger" :loading="changing === row.id" :disabled="!!changing && changing !== row.id" @click.stop="changeDeletion(row)">删除</el-button></template></div></template></el-table-column>
      </el-table>
      <footer class="library-footer"><span>时间按浏览器时区显示 · {{ Intl.DateTimeFormat().resolvedOptions().timeZone }} · {{ result.database }}</span><el-pagination v-model:current-page="filters.page" :page-size="15" :total="result.total" layout="prev, pager, next" @current-change="reload()" /></footer>
      </template>
    </div>
    <el-drawer :model-value="opened" class="library-drawer" size="min(1120px, 96vw)" destroy-on-close @close="closeDrawer">
      <template #header><div class="library-drawer-heading"><small>{{ selected?.kind === 'media' ? '媒体文档' : '知识库原文' }}</small><h2>{{ selected?.title }}</h2></div></template>
      <template v-if="selected">
        <el-alert v-if="selected.versions.some(item => item.duplicate_of_version_number)" title="历史中存在内容相同的重复提交" description="旧版本编号及发布引用保留，下面标明对应的相同内容；修复后再次上传相同文件会复用已有版本，不再新增编号。主动恢复历史版本仍会留下恢复记录。" type="warning" show-icon :closable="false" />
        <div class="library-document-tools"><span>最新录入 v{{ selected.current.version_number }} · {{ healthLabel(selected.health) }} · {{ published(selected) }}</span><div><el-button v-if="selected.kind === 'knowledge_base'" @click="emit('scan', selected.current.knowledge_document)">健康扫描</el-button><el-button v-if="selected.kind === 'media' && selected.health === 'pending_review'" type="success" :loading="approving === selected.id" @click="approve(selected)">确认此版</el-button><el-button @click="emit('edit', selected.current)">编辑最新正文</el-button><el-button type="primary" @click="emit('new-version', selected)">上传新版本</el-button><el-button type="danger" plain :loading="changing === selected.id" @click="changeDeletion(selected)"><el-icon><Delete /></el-icon>删除整份文件</el-button></div></div>
        <div class="library-version-layout">
          <nav class="library-version-list" aria-label="版本历史"><h3>版本历史</h3><button v-for="item in selected.versions" :key="item.version_id" :class="{ chosen: versionId === item.version_id }" @click="chooseVersion(item.version_id)"><div><b>v{{ item.version_number }}</b><span v-if="item.is_current">最新</span><span v-if="item.version_id === selected.published_version_id" class="published">发布记录</span></div><small v-if="item.duplicate_of_version_number">历史重复 · 与 v{{ item.duplicate_of_version_number }} 内容相同</small><small>{{ stamp(item.created_at) }}</small></button></nav>
          <div class="library-version-content" v-if="version"><div class="library-version-heading"><h3>v{{ version.version_number }} · 原件与产物</h3><el-button :disabled="version.is_current" :loading="restoring" @click="restoring = true; rollback()">恢复为新版本</el-button></div><LibraryVersionPanel :key="`${selected.id}:${versionId}`" :group="selected" :version="version" /></div>
        </div>
      </template>
    </el-drawer>
  </section>
</template>

<style scoped>
.library-trash-tabs { margin: 0 20px 16px; }
.file-library { display: grid; grid-template-columns: 205px minmax(0, 1fr); min-height: 570px; background: white; border: 1px solid #e1e7ef; border-radius: 14px; overflow: hidden; }
.library-folders { background: #f8faff; border-right: 1px solid #e5eaf3; padding: 25px 14px; }.folder-heading { font-size: 11px; font-weight: 700; color: #8692a7; letter-spacing: 2px; margin: 0 12px 20px; }
.library-folders button { width: 100%; display: flex; align-items: center; gap: 11px; padding: 13px 14px; border: 0; border-radius: 8px; background: none; color: #586b86; text-align: left; cursor: pointer; font: inherit; font-size: 13px; margin-bottom: 6px; }.library-folders button.nested { padding-left: 28px; }.library-folders button.chosen { color: #2e62b9; background: #e9f0fd; font-weight: 600; }.library-folders .el-icon { font-size: 19px; }
.folder-note { border-top: 1px solid #e0e7f3; margin: 35px 12px 0; padding-top: 20px; color: #8090a6; font-size: 11px; line-height: 1.9; }.folder-note b { color: #667993; font-weight: 500; }
.library-main { min-width: 0; }.library-toolbar { padding: 22px 24px 18px; display: flex; justify-content: space-between; align-items: center; gap: 15px; }.library-breadcrumb { display: flex; align-items: center; gap: 10px; font-size: 13px; color: #90a0b5; }.library-breadcrumb b { color: #304660; }.library-tools { display: flex; gap: 8px; }.library-tools .el-button + .el-button { margin-left: 0; }
.library-row-actions { display: flex; align-items: center; gap: 14px; white-space: nowrap; }.library-row-actions .el-button + .el-button { margin-left: 0; }.library-row-actions .el-icon, .library-document-tools .el-icon { margin-right: 4px; }.library-trash-note { margin: 0 16px 14px; width: auto; }.library-filename:disabled { cursor: default; opacity: .75; }
.library-search { display: flex; align-items: center; gap: 10px; padding: 0 24px 20px; }.library-search .el-input { max-width: 330px; }.library-search > span { margin-left: auto; color: #8a98ac; font-size: 12px; white-space: nowrap; }
.library-filename { display: flex; align-items: center; gap: 12px; background: none; border: 0; padding: 8px 0; text-align: left; color: #334b69; cursor: pointer; width: 100%; }.library-filename > span:last-child { min-width: 0; }.library-filename b { display: block; font-size: 13px; font-weight: 600; white-space: normal; overflow-wrap: anywhere; line-height: 1.6; }.library-filename:hover b { color: #3579d5; }.library-filename small { display: block; color: #8c9bb0; font-size: 11px; margin-top: 4px; }.library-file-icon { flex: 0 0 39px; height: 44px; border-radius: 9px; background: #eaf1ff; color: #5c86cf; display: grid; place-items: center; font-size: 23px; }.library-file-icon.media { color: #59968b; background: #e9f6f1; }
.library-cell-sub { display: block; font-size: 11px; color: #95a2b5; margin-top: 6px; }.library-footer { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 20px 24px; color: #8e9caf; font-size: 11px; }
.library-drawer-heading small { color: #8b9ab0; font-size: 11px; }.library-drawer-heading h2 { color: #2a405c; font-size: 18px; line-height: 1.6; margin: 6px 0 0; overflow-wrap: anywhere; }.library-document-tools { display: flex; justify-content: space-between; align-items: center; gap: 16px; border-bottom: 1px solid #e6ebf3; padding-bottom: 20px; margin-bottom: 20px; }.library-document-tools > span { color: #8292a9; font-size: 12px; }.library-document-tools > div { display: flex; flex-wrap: wrap; gap: 8px; }.library-document-tools .el-button + .el-button { margin-left: 0; }
.library-version-layout { display: grid; grid-template-columns: 185px minmax(0, 1fr); gap: 24px; }.library-version-list h3, .library-version-heading h3 { font-size: 13px; color: #526581; margin: 0 0 15px; }.library-version-list button { display: block; width: 100%; background: #f7f9fc; border: 1px solid transparent; border-radius: 8px; padding: 14px 12px; text-align: left; cursor: pointer; margin-bottom: 10px; color: #536983; }.library-version-list button.chosen { background: #f0f5ff; border-color: #b1c9f4; }.library-version-list button div { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }.library-version-list span { font-size: 10px; color: #7191c3; }.library-version-list .published { color: #388773; }.library-version-list small { display: block; color: #91a0b3; font-size: 10px; margin-top: 10px; }.library-version-content { min-width: 0; }.library-version-heading { display: flex; align-items: center; justify-content: space-between; margin-bottom: 16px; }.library-version-heading h3 { margin: 0; }
@media (max-width: 1050px) { .file-library { grid-template-columns: 155px minmax(0, 1fr); }.library-folders { padding: 20px 8px; }.library-search { flex-wrap: wrap; }.library-search > span { margin-left: 0; } }
@media (max-width: 650px) { .file-library { display: block; }.library-folders { display: flex; border-right: 0; border-bottom: 1px solid #e5eaf3; padding: 10px; gap: 5px; }.folder-heading, .folder-note { display: none; }.library-folders button, .library-folders button.nested { padding: 10px 7px; justify-content: center; margin: 0; font-size: 12px; }.library-toolbar, .library-search, .library-footer { padding-left: 12px; padding-right: 12px; }.library-footer, .library-document-tools { align-items: flex-start; flex-direction: column; }.library-version-layout { display: block; }.library-version-list { display: flex; gap: 8px; overflow-x: auto; margin-bottom: 16px; }.library-version-list h3 { display: none; }.library-version-list button { min-width: 155px; } }
.library-search { flex-wrap:wrap; }.library-search .el-select { width:160px; }.library-search :deep(.el-date-editor) { width:180px; flex:none; }
.library-row-actions { flex-wrap:wrap; gap:8px; }.library-document-tools > div { justify-content:flex-end; }
@media(max-width:650px) { .library-folders { flex-wrap:wrap; }.library-folders button { flex:1 0 28%; }.library-search > .el-input,.library-search > .el-select,.library-search :deep(.el-date-editor) { width:100%; max-width:none; }.library-document-tools > div { justify-content:flex-start; } }
</style>
