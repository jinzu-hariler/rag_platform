<script setup>
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

const state = ref({ connected: false, configured: false, bucket: '', region: '', endpoint: '', items: [] })
const loading = ref(false)
const busy = ref(false)
const prefix = ref('')
const lastResult = ref('')
const uploadOpen = ref(false)
const upload = reactive({ key: '', file: null, etag: '', replacing: false })
const editorOpen = ref(false)
const editor = reactive({ key: '', content: '', etag: '' })
const textSuffixes = /\.(txt|md|json|csv|log|yaml|yml)$/i

async function request(url, options = {}) {
  const response = await fetch(url, { cache: 'no-store', ...options })
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(payload.detail || `请求失败（HTTP ${response.status}）`)
  return payload
}
async function reload(token = '') {
  loading.value = true
  try {
    const query = new URLSearchParams({ prefix: prefix.value })
    if (token) query.set('continuation_token', token)
    const result = await request(`/api/tos/objects?${query}`)
    state.value = { ...result, items: token ? [...state.value.items, ...result.items] : result.items }
  } catch (error) {
    state.value = { ...state.value, connected: false, items: [], next_token: null, error: error.message }
  } finally { loading.value = false }
}
function sizeLabel(bytes) {
  return bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(2)} MB` : `${(bytes / 1024).toFixed(1)} KB`
}
function downloadUrl(key) { return `/api/tos/object?${new URLSearchParams({ key })}` }
function openUpload(row = null) {
  Object.assign(upload, { key: row?.key || '', file: null, etag: row?.etag || '', replacing: Boolean(row) })
  uploadOpen.value = true
}
function pickFile(event) {
  upload.file = event.target.files?.[0] || null
  if (!upload.replacing && !upload.key && upload.file) upload.key = upload.file.name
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
onMounted(() => reload())
</script>

<template>
  <section class="view-content tos-view" v-loading="loading">
    <section class="content-panel tos-connection">
      <div class="tos-heading"><div><h2>火山引擎 TOS 对象存储</h2><p>实时读取云端桶，与本地文档台账、方舟知识库同步状态分开。</p></div><el-tag :type="loading ? 'info' : state.connected ? 'success' : 'danger'" size="large">{{ loading ? '正在检查连接' : state.connected ? '已连接 · 云端列表读取成功' : '未连接' }}</el-tag></div>
      <dl><div><dt>存储桶</dt><dd>{{ state.bucket || '未配置' }}</dd></div><div><dt>区域</dt><dd>{{ state.region || '—' }}</dd></div><div><dt>服务地址</dt><dd>{{ state.endpoint || '—' }}</dd></div></dl>
      <small v-if="state.connected">最近列表请求 ID：{{ state.request_id }} · 列表读取成功不代表已验证写入/删除权限，操作时会显示真实结果。</small>
      <el-alert v-if="state.error" :title="state.error" type="error" :closable="false" show-icon />
    </section>
    <el-alert title="这里直接操作真实云端文件；替换和删除不会更新本地台账或方舟索引。DOC/PDF 等文件请下载查看，修改后替换；UTF-8 文本支持在线编辑（最大 1 MB）。" type="warning" :closable="false" show-icon />
    <el-alert v-if="lastResult" :title="lastResult" type="success" closable @close="lastResult = ''" />
    <section class="content-panel tos-files">
      <div class="tos-toolbar"><el-input v-model="prefix" placeholder="按对象路径前缀筛选" clearable @keyup.enter="reload()" aria-label="对象路径前缀" /><el-button :loading="loading" @click="reload()">检查连接 / 刷新</el-button><el-button type="primary" :disabled="!state.connected || busy" @click="openUpload()">上传文件</el-button></div>
      <el-table :data="state.items" row-key="key" empty-text="当前前缀下没有文件，或尚未连接" style="width: 100%">
        <el-table-column prop="key" label="云端文件 / 对象路径" min-width="310" show-overflow-tooltip />
        <el-table-column label="大小" width="100"><template #default="{ row }">{{ sizeLabel(row.size) }}</template></el-table-column>
        <el-table-column prop="last_modified" label="云端修改时间" min-width="210" />
        <el-table-column label="操作" width="275"><template #default="{ row }"><el-button tag="a" :href="downloadUrl(row.key)" text type="primary">下载</el-button><el-button v-if="textSuffixes.test(row.key)" text type="primary" :disabled="busy" @click="editText(row)">编辑文本</el-button><el-button text type="primary" :disabled="busy" @click="openUpload(row)">替换</el-button><el-button text type="danger" :disabled="busy" @click="remove(row)">删除</el-button></template></el-table-column>
      </el-table>
      <div class="tos-footer"><span>已加载 {{ state.items.length }} 个对象{{ state.next_token ? '，还有更多' : '' }}</span><el-button v-if="state.next_token" :loading="loading" @click="reload(state.next_token)">加载更多</el-button></div>
    </section>
    <el-dialog v-model="uploadOpen" :title="upload.replacing ? '替换云端文件' : '上传文件到火山云'" width="600px" destroy-on-close :close-on-click-modal="false">
      <el-form label-position="top"><el-form-item label="云端对象路径（含文件名）"><el-input v-model="upload.key" :disabled="upload.replacing" placeholder="例如 docs/资料.md" /></el-form-item><el-form-item label="本机文件（最大 20 MB）"><input type="file" @change="pickFile" /></el-form-item></el-form>
      <p>目标桶：{{ state.bucket }}。上传不覆盖同名对象；已有对象请使用“替换”。</p>
      <template #footer><el-button :disabled="busy" @click="uploadOpen = false">取消</el-button><el-button type="primary" :loading="busy" @click="saveUpload">{{ upload.replacing ? '替换云端文件' : '上传到火山云' }}</el-button></template>
    </el-dialog>
    <el-dialog v-model="editorOpen" :title="`编辑云端文本 · ${editor.key}`" width="min(900px, 95vw)" :close-on-click-modal="false">
      <el-input v-model="editor.content" type="textarea" :rows="20" spellcheck="false" aria-label="云端文本内容" />
      <template #footer><el-button :disabled="busy" @click="editorOpen = false">取消</el-button><el-button type="primary" :loading="busy" @click="saveText">保存到火山云</el-button></template>
    </el-dialog>
  </section>
</template>

<style scoped>
.tos-view { display: grid; gap: 16px; }
.tos-connection { padding: 22px; }
.tos-heading, .tos-toolbar, .tos-footer { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
h2 { margin: 0; font-size: 18px; color: #263b4d; }
p, small, dt, .tos-footer { color: #657780; font-size: 12px; line-height: 1.6; }
dl { display: flex; gap: 36px; flex-wrap: wrap; }
dd { margin: 5px 0 0; color: #263b4d; font-size: 14px; overflow-wrap: anywhere; }
.tos-toolbar, .tos-footer { padding: 16px; }
.tos-toolbar .el-input { flex: 1; min-width: 200px; }
.tos-footer { justify-content: flex-end; }
.tos-view :deep(.el-alert__title) { overflow-wrap: anywhere; }
</style>
