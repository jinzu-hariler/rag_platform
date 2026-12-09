<script setup>
import { onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { apiFetch } from '../api.js'

const emit = defineEmits(['changed'])
const statuses = { active: '有效', historical: '历史', superseded: '已被替代', retracted: '已删除 / 撤回' }
const verification = { verified: '已核验', unverified: '未核验', contested: '存在争议' }
const filters = reactive({ search: '', lifecycle_status: '', verification_status: '', page: 1, page_size: 20 })
const result = ref({ items: [], total: 0 })
const busy = ref(false), error = ref(''), selected = ref(null), detailOpen = ref(false)
const formOpen = ref(false), formRef = ref(null), editing = ref(null), saving = ref(false)
const sources = ref([]), sourceLoading = ref(false), sourceContent = ref('')
const form = reactive({})
let listSequence = 0, sourceSequence = 0, sourceListSequence = 0
const rules = Object.fromEntries(['subject', 'predicate', 'object', 'quote', 'reason'].map(key => [key, [{ required: true, whitespace: true, message: '请填写此项', trigger: 'blur' }]]))
rules.doc_id = [{ required: true, message: '请选择来源文档', trigger: 'change' }]
async function request(path, options = {}) {
  const response = await apiFetch(path, { cache: 'no-store', ...options, headers: { 'Content-Type': 'application/json', ...options.headers } })
  const data = await response.json()
  if (!response.ok) {
    const message = Array.isArray(data.detail) ? data.detail.map(item => item.msg).join('；') : data.detail
    throw new Error(message || `请求失败：${response.status}`)
  }
  return data
}
function restoreFilters() {
  const query = new URLSearchParams(location.search)
  filters.search = query.get('fact_q') || ''
  filters.lifecycle_status = Object.hasOwn(statuses, query.get('fact_status')) ? query.get('fact_status') : ''
  filters.verification_status = Object.hasOwn(verification, query.get('fact_verification')) ? query.get('fact_verification') : ''
  const page = Number(query.get('fact_page'))
  filters.page = Number.isSafeInteger(page) && page > 0 ? page : 1
}
function remember() {
  const url = new URL(location.href)
  for (const [key, value] of Object.entries({ fact_q: filters.search, fact_status: filters.lifecycle_status, fact_verification: filters.verification_status, fact_page: filters.page })) {
    if (value) url.searchParams.set(key, value); else url.searchParams.delete(key)
  }
  history.replaceState(null, '', url)
}
async function reload(reset = false) {
  if (reset) filters.page = 1
  const token = ++listSequence
  busy.value = true; error.value = ''; remember()
  try {
    const params = new URLSearchParams(Object.entries(filters).filter(([, value]) => value !== ''))
    const data = await request(`/api/claims?${params}`)
    if (token !== listSequence) return
    result.value = data
    if (!data.items.length && data.total && filters.page > 1) { filters.page = Math.ceil(data.total / filters.page_size); return reload() }
    if (!data.total && filters.page > 1) { filters.page = 1; remember() }
  } catch (err) { if (token === listSequence) error.value = err.message }
  finally { if (token === listSequence) busy.value = false }
}
async function inspect(row) {
  try { selected.value = await request(`/api/claims/${row.claim_id}`); detailOpen.value = true }
  catch (err) { ElMessage.error(err.message) }
}
async function loadSources(search = '') {
  const token = ++sourceListSequence
  try {
    const data = await request(`/api/documents?${new URLSearchParams({ lifecycle: 'active', search, page_size: '50' })}`)
    if (token === sourceListSequence) sources.value = data.items
  } catch (err) { ElMessage.error(err.message) }
}
async function chooseSource(docId) {
  const token = ++sourceSequence
  form.version_id = ''; sourceContent.value = ''
  if (!docId) return
  sourceLoading.value = true
  try {
    const doc = await request(`/api/documents/${docId}`)
    if (token !== sourceSequence) return
    form.version_id = `${docId}:v${doc.version}`; sourceContent.value = doc.content
  } catch (err) { ElMessage.error(err.message) }
  finally { if (token === sourceSequence) sourceLoading.value = false }
}
async function add() {
  editing.value = null; sourceContent.value = ''; ++sourceSequence; sourceLoading.value = false
  Object.assign(form, { doc_id: '', version_id: '', subject: '', predicate: '', object: '', quote: '', claim_type: 'fact', market: '', platform: '', objective: '', valid_from: '', valid_to: '', notes: '', reason: '' })
  formOpen.value = true
  await loadSources()
}
async function edit(row) {
  try {
    const detail = await request(`/api/claims/${row.claim_id}`)
    editing.value = detail.claim
    Object.assign(form, detail.claim, { reason: '' })
    sourceContent.value = detail.source_content
    sourceLoading.value = false; ++sourceSequence
    formOpen.value = true
  } catch (err) { ElMessage.error(err.message) }
}
async function saved() {
  await reload()
  emit('changed')
}
async function save() {
  if (!await formRef.value.validate().catch(() => false)) return
  if (!form.version_id) { ElMessage.warning('请等待来源文档加载完成'); return }
  saving.value = true
  try {
    const body = Object.fromEntries(['subject', 'predicate', 'object', 'quote', 'claim_type', 'market', 'platform', 'objective', 'valid_from', 'valid_to', 'notes', 'reason'].map(key => [key, form[key] || null]))
    body.notes = form.notes || ''
    if (editing.value) body.expected_revision = editing.value.revision
    else Object.assign(body, { doc_id: form.doc_id, version_id: form.version_id })
    const data = await request(editing.value ? `/api/claims/${editing.value.claim_id}` : '/api/claims', { method: editing.value ? 'PUT' : 'POST', body: JSON.stringify(body) })
    formOpen.value = false
    if (detailOpen.value) selected.value = data
    ElMessage.success('已保存，声明为未核验；来源文档需重新扫描')
    await saved()
  } catch (err) { ElMessage.error(err.message) }
  finally { saving.value = false }
}
async function changeState(row, restore = false) {
  try {
    const detail = await request(`/api/claims/${row.claim_id}`)
    const { value: reason } = await ElMessageBox.prompt(
      restore ? '恢复后为未核验状态，不自动恢复旧冲突结论或云端发布。请填写原因。' : '声明将从正常列表和声明检索中移除，保留原文及操作历史，可在“已删除 / 撤回”中恢复。请填写原因。',
      restore ? '恢复声明' : '删除声明',
      { type: 'warning', inputValidator: value => Boolean(value?.trim()) || '请填写操作原因', confirmButtonText: restore ? '恢复' : '删除', cancelButtonText: '取消' },
    )
    const data = await request(`/api/claims/${row.claim_id}${restore ? '/restore' : ''}`, {
      method: restore ? 'POST' : 'DELETE', body: JSON.stringify({ reason, expected_revision: detail.claim.revision }),
    })
    if (detailOpen.value) selected.value = data
    ElMessage.success(restore ? '声明已恢复为未核验' : '声明已删除，历史记录已保留')
    await saved()
  } catch (err) { if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message) }
}
function stamp(value) { return value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '未知' }
function popstate() { restoreFilters(); reload() }
defineExpose({ reload })
onMounted(() => { restoreFilters(); reload(); window.addEventListener('popstate', popstate) })
onUnmounted(() => window.removeEventListener('popstate', popstate))
</script>

<template>
  <section class="view-content claim-manager">
    <div class="claim-heading"><div><h2>声明台账</h2><p>管理知识文档中的事实与观点 · 每条声明关联原文版本</p></div><el-button type="primary" @click="add">新增声明</el-button></div>
    <el-alert title="人工维护不会修改文档原文或直接发布到云端；变更会保留记录，并要求重新进行健康扫描。" type="info" :closable="false" show-icon />
    <form class="claim-filters" @submit.prevent="reload(true)">
      <el-input v-model="filters.search" clearable placeholder="搜索声明、引文或来源文档" aria-label="搜索事实声明" />
      <el-select v-model="filters.lifecycle_status" clearable placeholder="全部未删除声明" aria-label="声明生命周期"><el-option v-for="(label, value) in statuses" :key="value" :label="label" :value="value" /></el-select>
      <el-select v-model="filters.verification_status" clearable placeholder="全部核验状态" aria-label="声明核验状态"><el-option v-for="(label, value) in verification" :key="value" :label="label" :value="value" /></el-select>
      <el-button native-type="submit" type="primary" plain>搜索</el-button><el-button :loading="busy" @click="reload()">刷新</el-button>
    </form>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon><el-button text @click="reload()">重试</el-button></el-alert>
    <div class="table-panel" v-loading="busy">
      <el-table :data="result.items" row-key="claim_id" empty-text="没有符合条件的声明，可调整筛选或新增声明">
        <el-table-column label="声明内容" min-width="300"><template #default="{ row }"><button class="claim-title" @click="inspect(row)">{{ row.subject }} · {{ row.predicate }} · {{ row.object }}</button><small>{{ row.claim_type === 'opinion' ? '观点' : '事实' }}<template v-if="row.market || row.platform"> · {{ [row.market, row.platform].filter(Boolean).join(' / ') }}</template></small></template></el-table-column>
        <el-table-column label="来源文档" min-width="230"><template #default="{ row }"><span>{{ row.document_title }}</span><small>{{ row.version_id.split(':').at(-1) }} · {{ row.document_lifecycle === 'active' ? '来源有效' : '来源不可用' }}</small></template></el-table-column>
        <el-table-column label="状态" width="160"><template #default="{ row }"><div class="claim-tags"><el-tag size="small" effect="plain">{{ statuses[row.lifecycle_status] }}</el-tag><el-tag size="small" :type="row.verification_status === 'contested' ? 'danger' : row.verification_status === 'verified' ? 'success' : 'info'" effect="plain">{{ verification[row.verification_status] }}</el-tag></div></template></el-table-column>
        <el-table-column label="操作" width="185" fixed="right"><template #default="{ row }"><el-button text @click="inspect(row)">查看</el-button><template v-if="row.lifecycle_status !== 'retracted' && row.document_lifecycle === 'active'"><el-button text @click="edit(row)">编辑</el-button><el-button text type="danger" @click="changeState(row)">删除</el-button></template></template></el-table-column>
      </el-table>
      <div class="table-footer"><span>共 {{ result.total }} 条 · 每页 20 条</span><el-pagination v-model:current-page="filters.page" :page-size="20" :total="result.total" :pager-count="5" layout="prev, pager, next" @current-change="reload()" /></div>
    </div>
    <el-drawer v-model="detailOpen" title="声明详情与操作记录" size="min(800px, 100vw)">
      <template v-if="selected"><h2>{{ selected.claim.subject }} · {{ selected.claim.predicate }} · {{ selected.claim.object }}</h2>
        <p>{{ selected.document_title }} · v{{ selected.version }} · {{ statuses[selected.claim.lifecycle_status] }} · {{ verification[selected.claim.verification_status] }}</p>
        <blockquote>{{ selected.claim.quote }}</blockquote>
        <p>市场：{{ selected.claim.market || '未指定' }} · 平台：{{ selected.claim.platform || '未指定' }} · 目标：{{ selected.claim.objective || '未指定' }}</p>
        <p>有效期：{{ selected.claim.valid_from || '未指定' }} 至 {{ selected.claim.valid_to || '未指定' }}</p>
        <p v-if="selected.claim.notes">备注：{{ selected.claim.notes }}</p>
        <el-button v-if="selected.can_restore && selected.document_lifecycle === 'active'" type="primary" @click="changeState(selected.claim, true)">恢复声明</el-button>
        <el-button v-if="selected.claim.lifecycle_status !== 'retracted' && selected.document_lifecycle === 'active'" @click="edit(selected.claim)">编辑声明</el-button>
        <details class="claim-source"><summary>查看此版本原文</summary><pre>{{ selected.source_content }}</pre></details>
        <h3>操作记录</h3><el-empty v-if="!selected.history.length" description="暂无人工维护记录，声明由系统抽取" />
        <article v-for="item in selected.history" :key="item.change_id" class="claim-history"><strong>{{ { create: '新增', update: '编辑', delete: '删除', restore: '恢复' }[item.action] }}</strong><small>{{ stamp(item.changed_at) }}</small><p>{{ item.reason }}</p><details><summary>查看变更前后内容</summary><p v-if="item.before">变更前：{{ item.before.subject }} · {{ item.before.predicate }} · {{ item.before.object }}</p><blockquote v-if="item.before">{{ item.before.quote }}</blockquote><p>变更后：{{ item.after.subject }} · {{ item.after.predicate }} · {{ item.after.object }} · {{ statuses[item.after.lifecycle_status] }}</p><blockquote>{{ item.after.quote }}</blockquote><p v-if="item.before?.notes !== item.after.notes">备注：{{ item.before?.notes || '无' }} → {{ item.after.notes || '无' }}</p></details></article>
        <small class="claim-id">{{ selected.claim.claim_id }} · {{ selected.claim.version_id }}</small>
      </template>
    </el-drawer>
    <el-dialog v-model="formOpen" :title="editing ? '编辑事实声明' : '新增事实声明'" width="min(800px, 95vw)" :close-on-click-modal="false" :close-on-press-escape="!saving" :show-close="!saving" @closed="formRef?.clearValidate()">
      <el-form ref="formRef" :model="form" :rules="rules" label-position="top" :disabled="saving">
        <el-form-item v-if="!editing" label="来源知识文档（当前版本）" prop="doc_id"><el-select v-model="form.doc_id" filterable remote :remote-method="loadSources" placeholder="输入文件名搜索来源文档" aria-label="来源知识文档" @change="chooseSource"><el-option v-for="doc in sources" :key="doc.doc_id" :value="doc.doc_id" :label="`${doc.name} · v${doc.version}`" /></el-select></el-form-item>
        <p v-else>来源版本：{{ form.version_id }}（修改声明不会改动原文）</p>
        <details v-if="sourceContent" class="claim-source"><summary>展开原文以复制引句</summary><pre>{{ sourceContent }}</pre></details>
        <p v-if="sourceLoading">正在读取来源原文…</p>
        <div class="claim-form-grid"><el-form-item label="主体" prop="subject"><el-input v-model="form.subject" maxlength="200" aria-label="声明主体" /></el-form-item><el-form-item label="关系" prop="predicate"><el-input v-model="form.predicate" maxlength="240" aria-label="声明关系" /></el-form-item></div>
        <el-form-item label="事实内容 / 对象" prop="object"><el-input v-model="form.object" type="textarea" :rows="2" maxlength="500" aria-label="声明事实内容" /></el-form-item>
        <el-form-item label="原文引句（必须与此版本原文一致）" prop="quote"><el-input v-model="form.quote" type="textarea" :rows="3" maxlength="20000" aria-label="声明原文引句" /></el-form-item>
        <div class="claim-form-grid"><el-form-item label="声明类型"><el-select v-model="form.claim_type" aria-label="声明类型"><el-option label="事实" value="fact" /><el-option label="观点" value="opinion" /></el-select></el-form-item><el-form-item label="市场"><el-input v-model="form.market" maxlength="200" /></el-form-item><el-form-item label="平台"><el-input v-model="form.platform" maxlength="200" /></el-form-item><el-form-item label="目标"><el-input v-model="form.objective" maxlength="200" /></el-form-item><el-form-item label="生效日期"><el-date-picker v-model="form.valid_from" type="date" value-format="YYYY-MM-DD" /></el-form-item><el-form-item label="失效日期"><el-date-picker v-model="form.valid_to" type="date" value-format="YYYY-MM-DD" /></el-form-item></div>
        <el-form-item label="备注"><el-input v-model="form.notes" type="textarea" maxlength="4000" /></el-form-item>
        <el-form-item label="操作原因" prop="reason"><el-input v-model="form.reason" maxlength="1000" aria-label="声明操作原因" /></el-form-item>
      </el-form>
      <template #footer><el-button :disabled="saving" @click="formOpen = false">取消</el-button><el-button type="primary" :loading="saving" :disabled="sourceLoading" @click="save">保存声明</el-button></template>
    </el-dialog>
  </section>
</template>

<style scoped>
.claim-heading { display:flex; align-items:center; justify-content:space-between; gap:16px; margin-bottom:18px; }
h2 { font-size:20px; line-height:1.6; margin:0; overflow-wrap:anywhere; }
p, small { color:#71717a; line-height:1.6; }
.claim-heading p { margin:4px 0 0; font-size:13px; }
.claim-filters { display:flex; flex-wrap:wrap; gap:10px; margin:20px 0; }
.claim-filters .el-input { flex:1; min-width:240px; }.claim-filters .el-select { width:180px; }
.claim-title { border:0; background:none; color:#27272a; font:inherit; text-align:left; cursor:pointer; padding:0; line-height:1.65; overflow-wrap:anywhere; }
.claim-title:hover { text-decoration:underline; }.claim-tags { display:flex; flex-wrap:wrap; gap:6px; }
small { display:block; font-size:11px; margin-top:5px; }.claim-id { overflow-wrap:anywhere; margin-top:24px; }
blockquote { margin:15px 0; padding:12px 16px; border-left:3px solid #d4d4d8; background:#fafafa; white-space:pre-wrap; overflow-wrap:anywhere; line-height:1.8; }
.claim-source { margin:15px 0; padding:12px; border:1px solid #e4e4e7; border-radius:7px; }summary { cursor:pointer; font-size:13px; }
pre { max-height:300px; overflow:auto; white-space:pre-wrap; overflow-wrap:anywhere; font-family:inherit; line-height:1.8; font-size:13px; }
.claim-history { padding:15px 0; border-bottom:1px solid #e4e4e7; }.claim-history strong { font-size:13px; }
.claim-form-grid { display:grid; grid-template-columns:1fr 1fr; gap:0 16px; }.claim-form-grid .el-date-editor { width:100%; }
.el-form-item .el-select { width:100%; }.el-table .el-button + .el-button { margin-left:0; }
@media(max-width:600px) { .claim-form-grid { grid-template-columns:1fr; }.claim-filters .el-input,.claim-filters .el-select { width:100%; flex:auto; }.table-footer { flex-wrap:wrap; gap:12px; } }
</style>
