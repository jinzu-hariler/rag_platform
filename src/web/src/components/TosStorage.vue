<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowDown, ArrowLeft, CopyDocument, Document, Folder, Refresh, Upload } from '@element-plus/icons-vue'
import { apiFetch, apiUrl } from '../api.js'

const state = ref({ connected: false, configured: false, bucket: '', region: '', endpoint: '', items: [], folders: [] })
const loading = ref(false)
const busy = ref(false)
const prefix = ref(new URLSearchParams(location.search).get('tos_prefix') || '')
const insideBucket = ref(new URLSearchParams(location.search).has('tos_bucket'))
const search = ref('')
const pathInput = ref(prefix.value)
const lastResult = ref('')
const detail = ref(null)
const uploadOpen = ref(false)
const upload = reactive({ key: '', file: null, etag: '', replacing: false })
const editorOpen = ref(false)
const editor = reactive({ key: '', content: '', etag: '' })
const textSuffixes = /\.(txt|md|json|csv|log|yaml|yml)$/i
let requestSequence = 0
const rows = computed(() => [
  ...state.value.folders.map(folder => ({ ...folder, folder: true })),
  ...state.value.items.map(item => ({ ...item, name: item.key.slice(prefix.value.length), folder: false })),
].filter(item => item.name.toLocaleLowerCase().includes(search.value.toLocaleLowerCase())))
const breadcrumbs = computed(() => {
  const parts = prefix.value.split('/')
  if (parts.at(-1) === '') parts.pop()
  return parts.map((name, index) => ({ name: name || '(空路径段)', key: `${parts.slice(0, index + 1).join('/')}/` }))
})

async function request(url, options = {}) {
  const response = await apiFetch(url, { cache: 'no-store', ...options })
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(payload.detail || `请求失败（HTTP ${response.status}）`)
  return payload
}
async function reload(token = '') {
  const sequence = ++requestSequence
  loading.value = true
  try {
    const query = new URLSearchParams({ prefix: insideBucket.value ? prefix.value : '', directory: 'true' })
    if (token) query.set('continuation_token', token)
    const result = await request(`/api/tos/objects?${query}`)
    if (sequence !== requestSequence) return
    const unique = items => [...new Map(items.map(item => [item.key, item])).values()]
    state.value = { ...result,
      items: token ? unique([...state.value.items, ...result.items]) : result.items,
      folders: token ? unique([...state.value.folders, ...result.folders]) : result.folders,
    }
  } catch (error) {
    if (sequence === requestSequence) state.value = { ...state.value, connected: false, items: [], folders: [], next_token: null, error: error.message }
  } finally { if (sequence === requestSequence) loading.value = false }
}
function navigate(key = '', enter = true, replace = false) {
  prefix.value = key
  pathInput.value = key
  insideBucket.value = enter
  search.value = ''
  const url = new URL(location.href)
  if (enter) url.searchParams.set('tos_bucket', state.value.bucket)
  else url.searchParams.delete('tos_bucket')
  if (key && enter) url.searchParams.set('tos_prefix', key)
  else url.searchParams.delete('tos_prefix')
  history[replace ? 'replaceState' : 'pushState']({}, '', url)
  reload()
}
function restoreNavigation() {
  const query = new URLSearchParams(location.search)
  prefix.value = query.get('tos_prefix') || ''
  pathInput.value = prefix.value
  insideBucket.value = query.has('tos_bucket')
  search.value = ''
  reload()
}
function goToPath() {
  const path = pathInput.value
  navigate(path && !path.endsWith('/') ? `${path}/` : path)
}
async function copyPath(key) {
  try { await navigator.clipboard.writeText(`tos://${state.value.bucket}/${key}`); ElMessage.success('TOS 路径已复制') }
  catch { ElMessage.warning('复制失败，请从文件详情复制路径') }
}
function dateLabel(value) {
  return value ? new Date(value).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) : '—'
}
function moreAction(command, row) {
  if (command === 'edit') editText(row)
  else if (command === 'replace') openUpload(row)
  else if (command === 'delete') remove(row)
  else if (command === 'copy') copyPath(row.key)
  else detail.value = row
}
function sizeLabel(bytes) {
  return bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(2)} MB` : `${(bytes / 1024).toFixed(1)} KB`
}
function downloadUrl(key) { return apiUrl(`/api/tos/object?${new URLSearchParams({ key })}`) }
function openUpload(row = null) {
  Object.assign(upload, { key: row?.key || prefix.value, file: null, etag: row?.etag || '', replacing: Boolean(row) })
  uploadOpen.value = true
}
function pickFile(event) {
  upload.file = event.target.files?.[0] || null
  if (!upload.replacing && (!upload.key || upload.key.endsWith('/')) && upload.file) upload.key += upload.file.name
}
async function saveUpload() {
  if (!upload.file || !upload.key) { ElMessage.warning('请选择文件并填写云端对象路径'); return }
  if (upload.file.size > 20 * 1024 * 1024) { ElMessage.warning('单个文件不能超过 20 MB'); return }
  if (upload.replacing) {
    try { await ElMessageBox.confirm(`将替换 ${upload.key} 的云端内容。此操作不修改本地知识台账，请确认已备份。`, '确认替换云端文件', { type: 'warning', confirmButtonText: '替换', cancelButtonText: '取消' }) }
    catch { return }
  }
  busy.value = true
  try {
    const body = new FormData()
    body.append('file', upload.file)
    const query = new URLSearchParams({ key: upload.key })
    if (upload.replacing) body.append('etag', upload.etag)
    else body.append('key', upload.key)
    const result = await request(upload.replacing ? `/api/tos/object?${query}` : '/api/tos/objects', { method: upload.replacing ? 'PUT' : 'POST', body })
    lastResult.value = `${upload.replacing ? '替换' : '上传'}成功：${result.key} · Request ID: ${result.request_id}`
    uploadOpen.value = false
    ElMessage.success(upload.replacing ? '云端文件已替换' : '文件已上传到火山云')
    await reload()
  } catch (error) { ElMessage.error(error.message) }
  finally { busy.value = false }
}
async function editText(row) {
  busy.value = true
  try {
    Object.assign(editor, await request(`/api/tos/object/content?${new URLSearchParams({ key: row.key })}`))
    editorOpen.value = true
  } catch (error) { ElMessage.error(error.message) }
  finally { busy.value = false }
}
async function saveText() {
  try { await ElMessageBox.confirm(`将直接覆盖火山云中的 ${editor.key}，不会生成本地知识版本。`, '确认保存到火山云', { type: 'warning', confirmButtonText: '保存到火山云', cancelButtonText: '取消' }) }
  catch { return }
  busy.value = true
  try {
    const body = new FormData()
    body.append('file', new File([editor.content], editor.key.split('/').pop(), { type: 'text/plain; charset=utf-8' }))
    body.append('etag', editor.etag)
    const result = await request(`/api/tos/object?${new URLSearchParams({ key: editor.key })}`, { method: 'PUT', body })
    lastResult.value = `修改成功：${result.key} · Request ID: ${result.request_id}`
    editorOpen.value = false
    ElMessage.success('文本已保存到火山云')
    await reload()
  } catch (error) { ElMessage.error(error.message) }
  finally { busy.value = false }
}
async function remove(row) {
  try { await ElMessageBox.confirm(`将直接删除 ${state.value.bucket}/${row.key}。这不是本地软删除，不保证可以恢复。`, '确认删除云端文件', { type: 'warning', confirmButtonText: '删除云端文件', cancelButtonText: '取消' }) }
  catch { return }
  busy.value = true
  try {
    const result = await request(`/api/tos/object?${new URLSearchParams({ key: row.key, etag: row.etag })}`, { method: 'DELETE' })
    lastResult.value = `删除成功：${result.key} · Request ID: ${result.request_id}`
    ElMessage.success('云端文件已删除')
    await reload()
  } catch (error) { ElMessage.error(error.message) }
  finally { busy.value = false }
}
defineExpose({ reload })
onMounted(() => { window.addEventListener('popstate', restoreNavigation); reload() })
onUnmounted(() => { requestSequence++; window.removeEventListener('popstate', restoreNavigation) })
</script>

<template>
  <section class="view-content tos-view" v-loading="loading">
    <div class="tos-heading"><div><h2>{{ insideBucket ? state.bucket || '文件列表' : '桶列表' }}</h2><p>{{ insideBucket ? '按文件夹逐层浏览云端文件，完整路径可在详情中查看或复制。' : '显示当前平台凭证配置的存储桶，点击桶名称查看文件。' }}</p></div><div class="tos-heading-actions"><el-tag :type="loading ? 'info' : state.connected ? 'success' : 'danger'">{{ loading ? '正在读取' : state.connected ? '云端已连接' : '未连接' }}</el-tag><el-button :icon="Refresh" :loading="loading" @click="reload()">刷新</el-button></div></div>
    <el-alert v-if="state.error" :title="state.error" type="error" :closable="false" show-icon />
    <el-alert v-if="lastResult" :title="lastResult" type="success" closable @close="lastResult = ''" />
    <section v-if="!insideBucket" class="content-panel tos-buckets">
      <el-table :data="state.bucket ? [state] : []" empty-text="尚未配置存储桶">
        <el-table-column label="桶名称" min-width="240"><template #default="{ row }"><button class="tos-name tos-bucket-name" @click="navigate()"><el-icon><Folder /></el-icon><span>{{ row.bucket }}</span></button></template></el-table-column>
        <el-table-column prop="region" label="区域" min-width="150" />
        <el-table-column prop="endpoint" label="服务地址" min-width="270" />
        <el-table-column label="连接状态" width="140"><template #default="{ row }"><el-tag :type="row.connected ? 'success' : 'danger'" effect="plain">{{ row.connected ? '可读取' : '未连接' }}</el-tag></template></el-table-column>
        <el-table-column label="操作" width="140"><template #default><el-button type="primary" plain size="small" @click="navigate()">查看文件</el-button></template></el-table-column>
      </el-table>
      <p class="tos-note">此处仅展示平台已配置的桶，不代表账号下全部桶。连接检查只验证读取权限，写入权限以实际操作结果为准。</p>
    </section>
    <template v-else>
    <el-alert title="平台内删除已纳入知识库同步台账的 TOS 对象后，会记录撤回任务并在下次同步撤回对应方舟索引。若直接在火山控制台删除，平台不会自动推断为下架；替换和编辑也不会自动发布新版。" type="warning" :closable="false" show-icon />
    <section class="content-panel tos-files">
      <div class="tos-toolbar"><el-button type="primary" :icon="Upload" :disabled="!state.connected || busy" @click="openUpload()">上传文件</el-button><el-input v-model="search" placeholder="筛选当前已加载的名称" clearable aria-label="筛选文件名称" /></div>
      <div class="tos-location"><el-button :icon="ArrowLeft" circle size="small" :aria-label="prefix ? '返回上级目录' : '返回桶列表'" @click="prefix ? navigate(breadcrumbs.at(-2)?.key || '') : navigate('', false)" /><el-breadcrumb separator="/"><el-breadcrumb-item><button @click="navigate('', false)">桶列表</button></el-breadcrumb-item><el-breadcrumb-item><button @click="navigate()">{{ state.bucket }}</button></el-breadcrumb-item><el-breadcrumb-item v-for="part in breadcrumbs" :key="part.key"><button :title="part.name" @click="navigate(part.key)">{{ part.name }}</button></el-breadcrumb-item></el-breadcrumb><el-button :icon="CopyDocument" circle size="small" aria-label="复制当前目录路径" @click="copyPath(prefix)" /></div>
      <form class="tos-path-form" @submit.prevent="goToPath"><span>目录路径</span><el-input v-model="pathInput" placeholder="输入目录路径，例如 docflow-kb-small/" aria-label="目录路径" clearable /><el-button native-type="submit">前往</el-button></form>
      <el-table :data="rows" row-key="key" :empty-text="state.error ? '读取失败，请刷新重试' : search ? '已加载项目中无匹配名称' : '当前目录为空'" style="width: 100%">
        <el-table-column label="文件名称" min-width="300" show-overflow-tooltip><template #default="{ row }"><button v-if="row.folder" class="tos-name" @click="navigate(row.key)"><el-icon class="tos-folder-icon"><Folder /></el-icon><span>{{ row.name }}</span></button><div v-else class="tos-name tos-file-name"><el-icon><Document /></el-icon><span>{{ row.name }}</span></div></template></el-table-column>
        <el-table-column label="类型" width="100"><template #default="{ row }">{{ row.folder ? '文件夹' : row.name.toLowerCase().endsWith('.tar.gz') ? 'TAR.GZ' : row.name.includes('.') ? row.name.split('.').pop().toUpperCase() : '文件' }}</template></el-table-column>
        <el-table-column label="大小" width="100"><template #default="{ row }">{{ row.folder ? '—' : sizeLabel(row.size) }}</template></el-table-column>
        <el-table-column label="修改时间（北京时间）" width="200"><template #default="{ row }">{{ dateLabel(row.last_modified) }}</template></el-table-column>
        <el-table-column label="操作" width="180" fixed="right"><template #default="{ row }"><div class="tos-row-actions"><el-button v-if="row.folder" size="small" type="primary" plain @click="navigate(row.key)">打开</el-button><template v-else><el-button tag="a" :href="downloadUrl(row.key)" size="small" type="primary" plain>下载</el-button><el-dropdown trigger="click" :disabled="busy" @command="moreAction($event, row)"><el-button size="small" :disabled="busy" :aria-label="`更多操作 · ${row.name}`">更多<el-icon class="tos-dropdown-arrow"><ArrowDown /></el-icon></el-button><template #dropdown><el-dropdown-menu><el-dropdown-item command="detail">文件详情</el-dropdown-item><el-dropdown-item command="copy">复制路径</el-dropdown-item><el-dropdown-item v-if="textSuffixes.test(row.key)" command="edit" divided>编辑文本</el-dropdown-item><el-dropdown-item command="replace">替换文件</el-dropdown-item><el-dropdown-item command="delete" divided class="tos-delete-action">删除文件</el-dropdown-item></el-dropdown-menu></template></el-dropdown></template></div></template></el-table-column>
      </el-table>
      <div class="tos-footer"><span>已加载 {{ state.folders.length }} 个文件夹、{{ state.items.length }} 个文件{{ search ? ` · 匹配 ${rows.length} 项` : '' }}{{ state.next_token ? '，还有更多' : '' }}</span><el-button v-if="state.next_token" :loading="loading" @click="reload(state.next_token)">加载更多</el-button></div>
    </section>
    </template>
    <el-dialog v-model="uploadOpen" :title="upload.replacing ? '替换云端文件' : '上传文件到火山云'" width="min(600px, 94vw)" destroy-on-close :close-on-click-modal="false">
      <el-form label-position="top"><el-form-item label="云端对象路径（含文件名）"><el-input v-model="upload.key" :disabled="upload.replacing" placeholder="例如 docs/资料.md" /></el-form-item><el-form-item label="本机文件（最大 20 MB）"><input type="file" @change="pickFile" /></el-form-item></el-form>
      <p>目标桶：{{ state.bucket }}。上传不覆盖同名对象；已有对象请使用“替换”。</p>
      <template #footer><el-button :disabled="busy" @click="uploadOpen = false">取消</el-button><el-button type="primary" :loading="busy" @click="saveUpload">{{ upload.replacing ? '替换云端文件' : '上传到火山云' }}</el-button></template>
    </el-dialog>
    <el-drawer :model-value="Boolean(detail)" title="文件详情" size="min(520px, 94vw)" @close="detail = null"><template v-if="detail"><dl class="tos-details"><div><dt>文件名称</dt><dd>{{ detail.name }}</dd></div><div><dt>存储桶</dt><dd>{{ state.bucket }}</dd></div><div><dt>完整对象路径</dt><dd>{{ detail.key }}</dd></div><div><dt>TOS 路径</dt><dd>{{ `tos://${state.bucket}/${detail.key}` }}</dd></div><div><dt>大小</dt><dd>{{ sizeLabel(detail.size) }}</dd></div><div><dt>修改时间（北京时间）</dt><dd>{{ dateLabel(detail.last_modified) }}</dd></div><div><dt>ETag</dt><dd>{{ detail.etag }}</dd></div></dl><el-button :icon="CopyDocument" @click="copyPath(detail.key)">复制完整路径</el-button></template></el-drawer>
    <el-dialog v-model="editorOpen" :title="`编辑云端文本 · ${editor.key}`" width="min(900px, 95vw)" :close-on-click-modal="false">
      <el-input v-model="editor.content" type="textarea" :rows="20" spellcheck="false" aria-label="云端文本内容" />
      <template #footer><el-button :disabled="busy" @click="editorOpen = false">取消</el-button><el-button type="primary" :loading="busy" @click="saveText">保存到火山云</el-button></template>
    </el-dialog>
  </section>
</template>

<style scoped>
.tos-view { display: grid; gap: 16px; }
.tos-heading, .tos-heading-actions, .tos-toolbar, .tos-footer { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
h2 { margin: 0; font-size: 18px; color: #263b4d; }
p, small, dt, .tos-footer { color: #657780; font-size: 12px; line-height: 1.6; }
dl { display: grid; gap: 20px; }
dd { margin: 5px 0 0; color: #263b4d; font-size: 14px; overflow-wrap: anywhere; }
.tos-toolbar, .tos-footer { padding: 16px; }
.tos-toolbar .el-input { width: 300px; max-width: 100%; }
.tos-files, .tos-buckets { min-width: 0; overflow: hidden; }
.tos-name { display: flex; align-items: center; gap: 10px; width: 100%; min-width: 0; border: 0; background: none; padding: 0; color: #2872aa; font: inherit; text-align: left; cursor: pointer; }
.tos-name span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tos-name .el-icon { flex: 0 0 22px; font-size: 21px; }
.tos-file-name { cursor: default; color: #334c62; }
.tos-file-name .el-icon { color: #81aada; }
.tos-folder-icon { color: #dca638; }
.tos-location { display: flex; align-items: flex-start; gap: 12px; padding: 0 16px 14px; }
.tos-location .el-breadcrumb { flex: 1; min-width: 0; line-height: 26px; }
.tos-location :deep(.el-breadcrumb__item) { max-width: 100%; }
.tos-location button:not(.el-button) { max-width: 200px; display: inline-block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; vertical-align: middle; color: #47789f; font: inherit; border: 0; background: transparent; padding: 0; cursor: pointer; }
.tos-path-form { display: flex; align-items: center; gap: 10px; padding: 0 16px 16px; }
.tos-path-form > span { font-size: 12px; color: #788b9a; white-space: nowrap; }
.tos-row-actions { display: flex; align-items: center; justify-content: flex-start; gap: 10px; white-space: nowrap; }
.tos-row-actions :deep(.el-button + .el-button) { margin-left: 0; }
.tos-row-actions :deep(.el-button) { min-width: 60px; height: 28px; padding: 0 12px; border-radius: 5px; }
.tos-dropdown-arrow { margin-left: 5px; }
.tos-delete-action { color: #d95151; }
.tos-note { padding: 0 16px; }
.tos-footer { justify-content: flex-end; }
.tos-view :deep(.el-alert__title) { overflow-wrap: anywhere; }
@media (max-width: 600px) { .tos-toolbar .el-input { width: 100%; } .tos-heading-actions { width: 100%; } .tos-path-form > span { display: none; } .tos-location button:not(.el-button) { max-width: 140px; } }
</style>
