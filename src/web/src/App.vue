<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

const activeView = ref('dashboard')
const loading = ref(false)
const error = ref('')
const dashboard = ref({ categories: [], labels: [] })
const documents = ref({ items: [], total: 0 })
const claims = ref({ items: [], total: 0 })
const reviews = ref({ items: [], total: 0 })
const categories = computed(() => dashboard.value.categories || [])

const documentFilters = reactive({ search: '', lifecycle: '', label: '', category: '', page: 1, page_size: 12 })
const claimFilters = reactive({ search: '', lifecycle_status: '', verification_status: '', category: '', page: 1, page_size: 12 })
const documentDraft = reactive({ search: '', lifecycle: '', label: '', category: '' })
const claimDraft = reactive({ search: '', lifecycle_status: '', verification_status: '', category: '' })
const reviewSearch = ref('')
const documentDialog = ref(false)
const documentDialogTitle = ref('新增原始文档')
const documentFormRef = ref()
const documentForm = reactive({ doc_id: '', relative_path: '', content: '', metadata: {} })
const reviewDrawer = ref(false)
const selectedReview = ref(null)
const reviewLabel = ref('normal')
const maintenanceDrawer = ref(false)
const selectedMaintenance = ref(null)
const processRunning = ref(false)
const scanningDocumentId = ref('')
const selectedDocuments = ref([])
const scanProgressVisible = ref(false)
const lastProcess = ref(null)
const versionDialog = ref(false)
const versionRows = ref([])
const versionDocument = ref(null)
const docflowFile = ref(null)
const docflowTarget = ref('auto')
const docflowMediaId = ref('')
const docflowRunning = ref(false)
const docflowResult = ref(null)
const docflowPreviewUrl = ref('')
const docflowProgress = ref({ stage: 'idle', label: '', percent: 0 })
const docflowRecords = ref({ items: [], total: 0, page: 1, page_size: 20, database: '' })
const docflowRecordPage = ref(1)
const docflowDocuments = ref([])
const docflowVersionTarget = ref('')
const docflowVersionDialog = ref(false)
const docflowVersionRows = ref([])
const docflowVersionDocument = ref(null)
const docflowRelationshipRows = ref([])
const docflowRelationshipDocumentId = ref('')
let scanPollTimer = null
let wasScanRunning = false

const navItems = [
  { key: 'dashboard', label: '总览', icon: 'Odometer', hint: '维护健康度' },
  { key: 'docflow', label: '文枢分流', icon: 'UploadFilled', hint: '路由与媒体资料包' },
  { key: 'documents', label: '原始文档', icon: 'Document', hint: '文件与版本' },
  { key: 'claims', label: '录入记录', icon: 'DataAnalysis', hint: '文档处理记录' },
  { key: 'reviews', label: '人工审批', icon: 'Warning', hint: '待处理队列' },
]

const viewMeta = computed(() => navItems.find((item) => item.key === activeView.value) || navItems[0])
const pendingCount = computed(() => dashboard.value.pending_reviews || 0)
const scanBusy = computed(() => Boolean(dashboard.value.scan?.running || scanningDocumentId.value))
const labelOptions = computed(() => {
  const keys = new Set(['normal', 'conflict', 'duplicate', 'superseded', 'scan_error', 'unscanned', 'to_delete', 'pending_review'])
  const labels = { normal: '正常', conflict: '冲突', duplicate: '重复', superseded: '已被更替', scan_error: '扫描失败', unscanned: '未扫描', to_delete: '待删除', pending_review: '待人工审批' }
  return [...keys].map((key) => ({ key, label: labels[key] || key }))
})
const categoryTotal = computed(() => categories.value.reduce((sum, item) => sum + item.value, 0))
const categoryGradient = computed(() => {
  const colors = ['#2c6e91', '#d48b4a', '#879b5a', '#8b6d9b', '#4f8f88', '#d26761', '#b7a276']
  if (!categoryTotal.value) return 'conic-gradient(#d9e1e8 0 100%)'
  let cursor = 0
  const stops = categories.value.map((item, index) => {
    const start = cursor
    cursor += (item.value / categoryTotal.value) * 100
    return `${colors[index % colors.length]} ${start}% ${cursor}%`
  })
  return `conic-gradient(${stops.join(', ')})`
})

async function api(path, options = {}) {
  const response = await fetch(path, { cache: 'no-store', headers: { 'Content-Type': 'application/json', ...(options.headers || {}) }, ...options })
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(payload.detail || `请求失败（${response.status}）`)
  return payload
}

async function loadDashboard() { dashboard.value = await api('/api/dashboard') }
async function loadDocuments() {
  const query = new URLSearchParams(Object.entries(documentFilters).filter(([, value]) => value !== null && value !== undefined && value !== ''))
  documents.value = await api(`/api/documents?${query}`)
}
async function loadClaims() {
  const query = new URLSearchParams(Object.entries(claimFilters).filter(([, value]) => value !== null && value !== undefined && value !== ''))
  claims.value = await api(`/api/claims?${query}`)
}
async function loadDocflowRecords() {
  docflowRecords.value = await api(`/api/docflow/records?page=${docflowRecordPage.value}&page_size=20`)
}
async function loadDocflowDocuments() {
  docflowDocuments.value = (await api('/api/docflow/documents')).items
}
async function loadReviews() {
  reviews.value = await api(`/api/reviews?status=pending&search=${encodeURIComponent(reviewSearch.value)}`)
}
async function pollScan() {
  try {
    await loadDashboard()
    const running = Boolean(dashboard.value.scan?.running)
    if (running || scanProgressVisible.value) await loadDocuments()
    if (wasScanRunning && !running) await Promise.all([loadDocuments(), loadClaims(), loadReviews()])
    wasScanRunning = running
  } catch (err) { error.value = err.message }
}
async function refreshAll() {
  loading.value = true
  error.value = ''
  try { await Promise.all([loadDashboard(), loadDocuments(), loadClaims(), loadReviews(), loadDocflowRecords(), loadDocflowDocuments()]) }
  catch (err) { error.value = err.message }
  finally { loading.value = false }
}
function switchView(view) {
  activeView.value = view
  if (view === 'reviews') loadReviews()
  if (view === 'claims') loadDocflowRecords()
  if (view === 'docflow') loadDocflowDocuments()
}
function selectDocflowFile(event) {
  const file = event.target.files?.[0] || null
  docflowFile.value = file
  docflowResult.value = null
  if (docflowPreviewUrl.value) URL.revokeObjectURL(docflowPreviewUrl.value)
  docflowPreviewUrl.value = file && file.type.startsWith('image/') ? URL.createObjectURL(file) : ''
}
async function submitDocflow() {
  if (!docflowFile.value) return ElMessage.warning('请先选择文件')
  docflowRunning.value = true
  docflowResult.value = null
  docflowProgress.value = { stage: 'queued', label: '已进入处理队列', percent: 1 }
  const form = new FormData()
  form.append('file', docflowFile.value)
  form.append('target', docflowTarget.value)
  if (docflowMediaId.value.trim()) form.append('media_id', docflowMediaId.value.trim())
  if (docflowVersionTarget.value) form.append('version_of_document_id', docflowVersionTarget.value)
  try {
    const payload = await new Promise((resolve, reject) => {
      const request = new XMLHttpRequest()
      request.open('POST', '/api/docflow/jobs/async')
      request.responseType = 'json'
      request.upload.addEventListener('progress', (event) => {
        const percent = event.lengthComputable ? Math.round((event.loaded / event.total) * 12) : 5
        docflowProgress.value = { stage: 'uploading', label: '正在上传文件', percent: Math.max(2, percent) }
      })
      request.addEventListener('load', () => {
        const result = request.response || {}
        if (request.status < 200 || request.status >= 300) reject(new Error(result.detail || `请求失败（${request.status}）`))
        else resolve(result)
      })
      request.addEventListener('error', () => reject(new Error('文件上传连接失败')))
      request.addEventListener('abort', () => reject(new Error('文件上传已取消')))
      request.send(form)
    })
    let job = payload
    while (job.status === 'running') {
      await new Promise((resolve) => window.setTimeout(resolve, 700))
      job = await api(`/api/docflow/jobs/${encodeURIComponent(payload.job_id)}`)
      if (job.progress) docflowProgress.value = job.progress
    }
    if (job.status !== 'completed') throw new Error(job.error || '文件处理失败')
    docflowProgress.value = job.progress || { stage: 'completed', label: '处理完成', percent: 100 }
    docflowResult.value = job.result
    await Promise.all([loadDocflowRecords(), loadDocflowDocuments()])
    ElMessage.success('文件处理完成')
  } catch (err) { ElMessage.error(err.message || '处理失败') }
  finally { docflowRunning.value = false }
}
function routeLabel(target) { return ({ media: '媒体服务', knowledge_base: '知识库' })[target] || target }
function processStatusType(status) { return ['succeeded', 'succeeded_no_fields', 'uploaded'].includes(status) ? 'success' : ['failed', 'llm_failed'].includes(status) ? 'danger' : 'warning' }
function processStatusLabel(status) {
  return ({ succeeded: '成功', succeeded_no_fields: '已搜索，未发现可补充字段', failed: '失败', llm_failed: 'LLM 处理失败', llm_unavailable: 'LLM 未配置', no_results: '无搜索结果', no_pages: '网页无法访问', not_applicable: '不适用', skipped_extraction_failed: '粗提取失败，已跳过', empty: '未提取到文本', uploaded: '已上传', skipped: '未配置', unavailable: 'SDK 不可用' })[status] || status || '未知'
}
function downloadDocflowArchive() {
  if (docflowResult.value?.archive_url) window.location.assign(docflowResult.value.archive_url)
}
function candidateLabel(type) {
  return ({ exact_duplicate: '文件完全重复', near_duplicate: '近似重复', supplement: '字段互补', conflict: '字段冲突', low_confidence: '低置信度' })[type] || type
}
function candidateType(type) {
  return ({ exact_duplicate: 'warning', near_duplicate: 'info', supplement: 'success', conflict: 'danger', low_confidence: 'warning' })[type] || 'info'
}
function candidateDecisionLabel(status) {
  return ({ pending: '待审核', confirmed: '已确认', rejected: '已拒绝' })[status] || status
}
function sourceSummary(source) {
  if (!source) return '无来源证据'
  if (typeof source === 'string') return source
  if (source.url) return `${source.title || source.url}${source.evidence ? `：${source.evidence}` : ''}`
  if (source.evidence) return `${source.kind || '来源'}：${source.evidence}`
  const entries = Object.entries(source).slice(0, 3).map(([field, item]) => `${field}：${item?.evidence || item?.url || item?.kind || '有记录'}`)
  return entries.join('；') || '来源证据已保存'
}
async function decideDocflowCandidate(candidate, decision) {
  try {
    await api(`/api/docflow/candidates/${encodeURIComponent(candidate.candidate_id)}/decision`, { method: 'POST', body: JSON.stringify({ decision }) })
    if (docflowResult.value?.document_id) {
      docflowResult.value.candidates = (await api(`/api/docflow/candidates?document_id=${encodeURIComponent(docflowResult.value.document_id)}&version_id=${encodeURIComponent(docflowResult.value.version_id)}`)).items
      await loadDocflowRelationships(docflowResult.value.document_id)
    }
    await Promise.all([loadDocflowRecords(), loadDocflowDocuments()])
    ElMessage.success(decision === 'confirmed' ? '关联已确认' : '候选已拒绝')
  } catch (err) { ElMessage.error(err.message || '候选处理失败') }
}
async function showDocflowVersions(document) {
  try {
    docflowVersionDocument.value = document
    docflowVersionRows.value = (await api(`/api/docflow/documents/${encodeURIComponent(document.document_id)}/versions`)).items
    docflowVersionDialog.value = true
  } catch (err) { ElMessage.error(err.message || '读取版本历史失败') }
}
async function rollbackDocflowVersion(version) {
  try {
    await ElMessageBox.confirm(`将当前版本回滚到 v${version.version_number}。系统会保留原版本，并创建新的回滚版本。`, '回滚 DocFlow 文档', { type: 'warning', confirmButtonText: '创建回滚版本', cancelButtonText: '取消' })
    await api(`/api/docflow/documents/${encodeURIComponent(docflowVersionDocument.value.document_id)}/rollback`, {
      method: 'POST', body: JSON.stringify({ target_version_id: version.version_id }),
    })
    docflowVersionRows.value = (await api(`/api/docflow/documents/${encodeURIComponent(docflowVersionDocument.value.document_id)}/versions`)).items
    await Promise.all([loadDocflowRecords(), loadDocflowDocuments()])
    ElMessage.success('已创建回滚版本')
  } catch (err) { if (err !== 'cancel') ElMessage.error(err.message || '回滚失败') }
}
async function loadDocflowRelationships(documentId) {
  docflowRelationshipDocumentId.value = documentId
  try {
    docflowRelationshipRows.value = (await api(`/api/docflow/relationships?document_id=${encodeURIComponent(documentId)}`)).items
  } catch (err) { ElMessage.error(err.message || '读取跨文档来源失败') }
}
function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}
function statusType(status) {
  return { active: 'success', historical: 'info', superseded: 'warning', retracted: 'danger', verified: 'success', contested: 'danger', unverified: 'warning', pending_review: 'warning' }[status] || 'info'
}
function labelType(label) { return ['冲突', '扫描失败'].includes(label) ? 'danger' : ['重复', '已被更替', '待删除', '未扫描', '待人工审批'].includes(label) ? 'warning' : 'info' }
function displayStatus(status) { return { active: '活跃', missing: '缺失', deleted: '已软删除', historical: '历史', superseded: '已被更替', retracted: '已撤回', verified: '已核验', contested: '已争议', unverified: '未核验' }[status] || status }
function editDocument(record) {
  documentDialogTitle.value = '编辑原始文档'
  Object.assign(documentForm, { doc_id: record.doc_id, relative_path: record.relative_path, content: '', metadata: record.metadata || {} })
  api(`/api/documents/${record.doc_id}`).then((item) => {
    const metadata = { ...(item.metadata || {}) }
    if (metadata.maintenance_label_keys) metadata.maintenance_labels = metadata.maintenance_label_keys
    delete metadata.maintenance_label_keys
    delete metadata.maintenance_labels_display
    delete metadata.maintenance_status_display
    Object.assign(documentForm, { content: item.content, metadata })
    documentDialog.value = true
  }).catch((err) => { ElMessage.error(err.message) })
}
function createDocument() {
  documentDialogTitle.value = '新增原始文档'
  Object.assign(documentForm, { doc_id: '', relative_path: '', content: '', metadata: {} })
  documentDialog.value = true
}
async function saveDocument() {
  if (!documentForm.relative_path.trim() || !documentForm.content.trim()) return ElMessage.warning('文件名和正文不能为空')
  try {
    if (documentForm.doc_id) await api(`/api/documents/${documentForm.doc_id}`, { method: 'PUT', body: JSON.stringify({ content: documentForm.content, metadata: documentForm.metadata }) })
    else await api('/api/documents', { method: 'POST', body: JSON.stringify({ relative_path: documentForm.relative_path, content: documentForm.content, metadata: documentForm.metadata }) })
    ElMessage.success('文档已保存'); documentDialog.value = false; await refreshAll()
  } catch (err) { ElMessage.error(err.message) }
}
async function deleteDocument(record) {
  try {
    await ElMessageBox.confirm(`确定软删除“${record.name}”？原文件和版本会保留 30 天。`, '删除文档', { type: 'warning', confirmButtonText: '软删除', cancelButtonText: '取消' })
    await api(`/api/documents/${record.doc_id}`, { method: 'DELETE' }); ElMessage.success('文档已删除'); await refreshAll()
  } catch (err) { if (err !== 'cancel') ElMessage.error(err.message || '删除失败') }
}
function openReview(item) { selectedReview.value = item; reviewLabel.value = item.proposed_relation === 'contradicts' ? 'conflict' : item.proposed_relation === 'duplicate' ? 'duplicate' : 'normal'; reviewDrawer.value = true }
async function openMaintenance(record) {
  try {
    selectedMaintenance.value = await api(`/api/documents/${encodeURIComponent(record.doc_id)}/maintenance`)
    maintenanceDrawer.value = true
  } catch (err) { ElMessage.error(err.message) }
}
async function decideReview(item) {
  try {
    await api(`/api/reviews/${item.task_id}/decision`, { method: 'POST', body: JSON.stringify({ label: reviewLabel.value }) })
    ElMessage.success(`文章已标记为“${labelText(reviewLabel.value)}”`); reviewDrawer.value = false; await refreshAll()
  } catch (err) { ElMessage.error(err.message) }
}
function labelText(label) { return ({ normal: '正常', conflict: '冲突', duplicate: '重复', superseded: '已被更替', to_delete: '待删除', scan_error: '扫描失败', unscanned: '未扫描' })[label] || label }
function handleDocumentSelection(rows) {
  const visibleIds = new Set(documents.value.items.map((item) => item.doc_id))
  selectedDocuments.value = [
    ...selectedDocuments.value.filter((item) => !visibleIds.has(item.doc_id)),
    ...rows,
  ]
}
async function openScanProgress() {
  scanProgressVisible.value = true
  await loadDashboard()
}
async function scanDocument(record) {
  scanningDocumentId.value = record.doc_id
  try {
    const result = await api(`/api/documents/${encodeURIComponent(record.doc_id)}/scan`, { method: 'POST' })
    ElMessage.success(`“${record.name}”已加入单篇扫描`)
    await openScanProgress()
    await refreshAll()
    return result
  } catch (err) { ElMessage.error(err.message || '单篇扫描失败') }
  finally { scanningDocumentId.value = '' }
}
async function scanSelectedDocuments() {
  const records = selectedDocuments.value.filter((item) => item.lifecycle === 'active')
  if (!records.length) return ElMessage.warning('请先选择至少一篇活跃文档')
  try {
    const result = await api('/api/documents/scan', {
      method: 'POST',
      body: JSON.stringify({ document_ids: records.map((item) => item.doc_id) }),
    })
    selectedDocuments.value = []
    ElMessage.success(`已加入 ${result.queued || records.length} 篇文档的批量扫描`)
    await openScanProgress()
    await refreshAll()
  } catch (err) { ElMessage.error(err.message || '批量扫描失败') }
}
async function runProcess(fullScan = false) {
  if (fullScan) {
    try { await ElMessageBox.confirm('全量扫描会逐篇调用维护 Agent，可能需要较长时间。确定继续吗？', '全量维护扫描', { type: 'warning', confirmButtonText: '开始扫描', cancelButtonText: '取消' }) }
    catch { return }
  }
  processRunning.value = true
  try {
    lastProcess.value = await api(`/api/process?full_scan=${fullScan}`, { method: 'POST' })
    ElMessage.success(fullScan ? `全量扫描已加入后台（${lastProcess.value.queued || 0} 篇）` : `增量扫描已加入后台（${lastProcess.value.queued || 0} 篇）`)
    await openScanProgress()
    await refreshAll()
  }
  catch (err) { ElMessage.error(err.message) }
  finally { processRunning.value = false }
}
function applyDocumentFilters() { Object.assign(documentFilters, { search: documentDraft.search || '', lifecycle: documentDraft.lifecycle || '', label: documentDraft.label || '', category: documentDraft.category || '', page: 1 }); loadDocuments() }
function applyClaimFilters() { Object.assign(claimFilters, { search: claimDraft.search || '', lifecycle_status: claimDraft.lifecycle_status || '', verification_status: claimDraft.verification_status || '', category: claimDraft.category || '', page: 1 }); loadClaims() }
function goToReviews() { activeView.value = 'reviews'; loadReviews() }
async function showVersions(record) {
  try { versionDocument.value = record; versionRows.value = (await api(`/api/documents/${record.doc_id}/versions`)).items; versionDialog.value = true }
  catch (err) { ElMessage.error(err.message) }
}
async function rollbackVersion(version) {
  try {
    await ElMessageBox.confirm(`将当前文档回滚到 v${version.version}，系统会创建一个新的版本快照。`, '版本回滚', { type: 'warning', confirmButtonText: '确认回滚', cancelButtonText: '取消' })
    await api(`/api/documents/${versionDocument.value.doc_id}/rollback`, { method: 'POST', body: JSON.stringify({ version: version.version }) })
    ElMessage.success('已创建回滚版本'); versionDialog.value = false; await refreshAll()
  } catch (err) { if (err !== 'cancel') ElMessage.error(err.message || '回滚失败') }
}
async function restoreDocument(record) {
  try { await api(`/api/documents/${record.doc_id}/restore`, { method: 'POST' }); ElMessage.success('文档已恢复'); await refreshAll() }
  catch (err) { ElMessage.error(err.message) }
}
async function purgeDeleted() {
  try {
    await ElMessageBox.confirm('只会物理删除软删除超过 30 天的文档，操作不可恢复。', '清理过期文档', { type: 'warning', confirmButtonText: '清理', cancelButtonText: '取消' })
    const result = await api('/api/maintenance/purge', { method: 'POST' })
    ElMessage.success(`已清理 ${result.purged} 篇过期文档`); await refreshAll()
  } catch (err) { if (err !== 'cancel') ElMessage.error(err.message || '清理失败') }
}
onMounted(async () => {
  await refreshAll()
  wasScanRunning = Boolean(dashboard.value.scan?.running)
  scanPollTimer = window.setInterval(() => {
    if (dashboard.value.scan?.running || scanProgressVisible.value) pollScan()
  }, 2000)
})
onUnmounted(() => {
  if (scanPollTimer) window.clearInterval(scanPollTimer)
  if (docflowPreviewUrl.value) URL.revokeObjectURL(docflowPreviewUrl.value)
})
</script>

<template>
  <div class="screen-shell" v-loading="loading">
    <aside class="side-rail">
      <div class="brand-lockup"><div class="brand-mark">S</div><div><strong>SCREEN</strong><small>知识库维护台</small></div></div>
      <div class="rail-section-label">工作区</div>
      <button v-for="item in navItems" :key="item.key" class="nav-item" :class="{ active: activeView === item.key }" @click="switchView(item.key)">
        <el-icon><component :is="item.icon" /></el-icon><span><b>{{ item.label }}</b><small>{{ item.hint }}</small></span><em v-if="item.key === 'reviews' && pendingCount">{{ pendingCount }}</em>
      </button>
      <div class="rail-footer"><div class="connection-dot"></div><div><b>维护服务在线</b><small>PostgreSQL · 本地文件</small></div></div>
    </aside>

    <main class="main-stage">
      <header class="topbar"><div><div class="eyebrow">{{ activeView === 'docflow' ? 'DOCFLOW / ROUTING OPS' : 'SCREEN / KNOWLEDGE OPS' }}</div><h1>{{ viewMeta.label }}</h1><p>{{ viewMeta.hint }} · {{ new Date().toLocaleDateString('zh-CN') }} <el-tag v-if="dashboard.scan?.running" type="warning" size="small" effect="plain" class="scan-badge">后台{{ dashboard.scan.run_type === 'incremental_scan' ? '增量' : dashboard.scan.run_type === 'document_scan' ? '单篇' : dashboard.scan.run_type === 'batch_scan' ? '批量' : '全量' }}扫描中 {{ dashboard.scan.percent || 0 }}%</el-tag><el-tag v-else-if="dashboard.scan?.status === 'interrupted'" type="danger" size="small" effect="plain" class="scan-badge">上次扫描已中断</el-tag></p></div><div v-if="activeView !== 'docflow'" class="top-actions"><el-button circle text @click="refreshAll" title="刷新"><el-icon><Refresh /></el-icon></el-button><el-button plain :loading="processRunning" @click="runProcess(true)"><el-icon><Finished /></el-icon>全量扫描</el-button><el-button type="primary" :loading="processRunning" @click="runProcess(false)"><el-icon><VideoPlay /></el-icon>增量扫描</el-button></div></header>
      <el-alert v-if="error" :title="error" type="error" show-icon closable @close="error = ''" class="page-alert" />

      <section v-if="activeView === 'dashboard'" class="view-content dashboard-view">
        <div class="metric-grid">
          <div class="metric-panel accent-blue"><div class="metric-label">原始文档</div><strong>{{ dashboard.documents_total || 0 }}</strong><span>活跃 {{ dashboard.active_documents || 0 }} · 缺失 {{ dashboard.missing_documents || 0 }}</span></div>
          <div class="metric-panel accent-orange"><div class="metric-label">事实声明</div><strong>{{ dashboard.claims_total || 0 }}</strong><span>已核验 {{ dashboard.verified_claims || 0 }} · 争议 {{ dashboard.contested_claims || 0 }}</span></div>
          <div class="metric-panel accent-red clickable" @click="goToReviews"><div class="metric-label">待人工审批</div><strong>{{ dashboard.pending_reviews || 0 }}</strong><span>需要介入的维护任务 <el-icon><ArrowRight /></el-icon></span></div>
          <div class="metric-panel accent-green"><div class="metric-label">当前版本</div><strong>{{ dashboard.reconcile?.modified || 0 }}</strong><span>本次扫描发现变更</span></div>
        </div>
        <div class="dashboard-grid">
          <section class="content-panel category-panel"><div class="panel-heading"><div><h2>文档分类</h2><p>按文件名识别的原始知识分布</p></div><el-button text @click="switchView('documents')">查看文档 <el-icon><ArrowRight /></el-icon></el-button></div><div class="category-body"><div class="pie-chart" :style="{ background: categoryGradient }"><div class="pie-hole"><strong>{{ categoryTotal }}</strong><span>篇文档</span></div></div><div class="legend-list"><div v-for="(item, index) in categories" :key="item.name" class="legend-row"><i :class="`legend-dot dot-${index % 7}`"></i><span>{{ item.name }}</span><b>{{ item.value }}</b></div><div v-if="!categories.length" class="empty-copy">还没有文档分类数据</div></div></div></section>
          <section class="content-panel status-panel"><div class="panel-heading"><div><h2>维护状态</h2><p>当前声明的可用性分布</p></div></div><div class="status-list"><div class="status-row"><span><i class="status-dot green"></i>已核验</span><strong>{{ dashboard.verified_claims || 0 }}</strong><div class="status-track"><i :style="{ width: `${dashboard.claims_total ? dashboard.verified_claims / dashboard.claims_total * 100 : 0}%` }"></i></div></div><div class="status-row"><span><i class="status-dot amber"></i>未核验</span><strong>{{ dashboard.unverified_claims || 0 }}</strong><div class="status-track"><i class="amber-fill" :style="{ width: `${dashboard.claims_total ? dashboard.unverified_claims / dashboard.claims_total * 100 : 0}%` }"></i></div></div><div class="status-row"><span><i class="status-dot red"></i>存在争议</span><strong>{{ dashboard.contested_claims || 0 }}</strong><div class="status-track"><i class="red-fill" :style="{ width: `${dashboard.claims_total ? dashboard.contested_claims / dashboard.claims_total * 100 : 0}%` }"></i></div></div></div><div class="status-note"><el-icon><InfoFilled /></el-icon><span>待审批内容不会静默进入最终结论，可在“人工审批”中逐条处理。</span></div></section>
        </div>
        <section class="content-panel activity-panel"><div class="panel-heading"><div><h2>本次扫描</h2><p>文件系统与维护台账的最新同步结果</p></div><el-tag :type="dashboard.scan?.running ? 'warning' : dashboard.scan?.status === 'failed' ? 'danger' : 'success'" effect="plain">{{ dashboard.scan?.running ? '进行中' : dashboard.scan?.status === 'completed' ? '已完成' : dashboard.scan?.status === 'interrupted' ? '已中断' : '已连接' }}</el-tag></div><div v-if="dashboard.scan?.total" class="scan-progress"><div class="scan-progress-meta"><span>{{ dashboard.scan.run_type === 'incremental_scan' ? '增量维护进度' : dashboard.scan.run_type === 'document_scan' ? '单篇维护进度' : dashboard.scan.run_type === 'batch_scan' ? '批量维护进度' : '全量维护进度' }}</span><b>{{ dashboard.scan.completed || 0 }} / {{ dashboard.scan.total }} 篇</b></div><el-progress :percentage="dashboard.scan.percent || 0" :status="dashboard.scan.status === 'failed' ? 'exception' : dashboard.scan.running ? undefined : 'success'" /><small>成功 {{ dashboard.scan.succeeded || 0 }} · 失败 {{ dashboard.scan.failed || 0 }}<span v-if="dashboard.scan.error"> · {{ dashboard.scan.error }}</span></small></div><div class="scan-grid"><div><span>新增</span><strong>{{ dashboard.reconcile?.added || 0 }}</strong></div><div><span>修改</span><strong>{{ dashboard.reconcile?.modified || 0 }}</strong></div><div><span>未变化</span><strong>{{ dashboard.reconcile?.unchanged || 0 }}</strong></div><div><span>缺失</span><strong>{{ dashboard.reconcile?.missing || 0 }}</strong></div></div></section>
      </section>

      <section v-else-if="activeView === 'docflow'" class="view-content docflow-view">
        <section class="docflow-upload">
          <div class="docflow-upload-head"><div><h2>导入文件</h2><p>查看路由、粗提取字段、联网补充证据和媒体交付包</p></div><el-tag effect="plain" type="info">最大 20 MB</el-tag></div>
          <div class="docflow-controls">
            <label class="docflow-file-picker"><el-icon><UploadFilled /></el-icon><span>{{ docflowFile?.name || '选择文件' }}</span><input type="file" accept=".png,.jpg,.jpeg,.webp,.bmp,.pdf,.docx,.xlsx,.pptx,.txt,.md,.html" @change="selectDocflowFile"></label>
            <el-select v-model="docflowTarget" aria-label="上传入口" class="docflow-target"><el-option label="自动识别" value="auto" /><el-option label="媒体资料" value="media" /><el-option label="知识库资料" value="knowledge_base" /><el-option label="媒体 + 知识库" value="both" /></el-select>
            <el-select v-model="docflowVersionTarget" aria-label="文档版本" class="docflow-version-target" filterable placeholder="新建文档"><el-option label="新建逻辑文档" value="" /><el-option v-for="item in docflowDocuments" :key="item.document_id" :label="`${item.filename} · v${item.version_number} · ${item.document_id.slice(0, 12)}`" :value="item.document_id" /></el-select>
            <el-input v-model="docflowMediaId" aria-label="媒体 ID" placeholder="媒体 ID（可选）" class="docflow-media-id" />
            <el-button type="primary" :loading="docflowRunning" :disabled="!docflowFile" @click="submitDocflow"><el-icon><Finished /></el-icon>处理文件</el-button>
          </div>
          <div v-if="docflowRunning" class="docflow-live-progress" aria-live="polite">
            <div class="docflow-live-progress-head"><strong>{{ docflowProgress.label || '正在处理文件' }}</strong><span>{{ docflowProgress.percent || 0 }}%</span></div>
            <el-progress :percentage="docflowProgress.percent || 0" :show-text="false" />
            <div class="docflow-stage-list"><span :class="{ active: docflowProgress.percent >= 5 }">导入</span><span :class="{ active: docflowProgress.percent >= 20 }">提取</span><span :class="{ active: docflowProgress.percent >= 35 }">路由</span><span :class="{ active: docflowProgress.percent >= 48 }">写入 TOS</span><span :class="{ active: docflowProgress.percent >= 62 }">联网搜索</span><span :class="{ active: docflowProgress.percent >= 88 }">生成交付包</span></div>
          </div>
          <div v-if="docflowPreviewUrl" class="docflow-input-preview"><img :src="docflowPreviewUrl" :alt="docflowFile?.name || '上传文件预览'"><span>{{ docflowFile?.name }}</span></div>
        </section>

        <template v-if="docflowResult">
          <section class="docflow-result-head">
            <div><div class="docflow-kicker">处理结果</div><h2>{{ docflowResult.filename }}</h2><p>文档 ID <code>{{ docflowResult.document_id }}</code><span v-if="docflowResult.version_id"> · 版本 ID <code>{{ docflowResult.version_id }}</code></span></p></div>
            <div class="toolbar-actions"><el-button plain @click="showDocflowVersions(docflowResult)">版本历史</el-button><el-button v-if="docflowResult.archive_url" type="primary" @click="downloadDocflowArchive"><el-icon><Download /></el-icon>下载媒体包</el-button></div>
          </section>
          <section class="docflow-summary">
            <div class="docflow-summary-row"><span>路由目标</span><div><el-tag v-for="target in docflowResult.route.targets" :key="target" effect="plain" type="success">{{ routeLabel(target) }}</el-tag><el-tag v-if="!docflowResult.route.targets.length" effect="plain" type="warning">待确认</el-tag></div></div>
            <div class="docflow-summary-row"><span>路由依据</span><p>{{ docflowResult.route.reason.join('；') }}</p></div>
            <div class="docflow-summary-row"><span>粗提取</span><div class="docflow-summary-detail"><el-tag :type="processStatusType(docflowResult.processing.extraction.status)" effect="plain">{{ processStatusLabel(docflowResult.processing.extraction.status) }}</el-tag><p v-if="docflowResult.processing.extraction.error">{{ docflowResult.processing.extraction.error }}</p></div></div>
            <div class="docflow-summary-row"><span>联网补充</span><div class="docflow-summary-detail"><el-tag :type="processStatusType(docflowResult.processing.web_research.status)" effect="plain">{{ processStatusLabel(docflowResult.processing.web_research.status) }}</el-tag><p v-if="docflowResult.processing.web_research.query">{{ docflowResult.processing.web_research.query }} · LLM {{ docflowResult.processing.web_research.llm_used ? '已调用' : '未调用' }}</p><p v-if="docflowResult.processing.web_research.reason">{{ docflowResult.processing.web_research.reason }}</p></div></div>
            <div class="docflow-summary-row"><span>TOS 原件</span><div class="docflow-summary-detail"><el-tag :type="processStatusType(docflowResult.processing.tos_upload.status)" effect="plain">{{ processStatusLabel(docflowResult.processing.tos_upload.status) }}</el-tag><a v-if="docflowResult.processing.tos_upload.uri" :href="docflowResult.processing.tos_upload.uri">{{ docflowResult.processing.tos_upload.uri }}</a><p v-else>{{ docflowResult.processing.tos_upload.reason }}</p></div></div>
            <div v-if="docflowResult.media_id" class="docflow-summary-row"><span>媒体记录</span><div><code>{{ docflowResult.media_id }}</code><p>{{ docflowResult.media_name || '媒体名称尚未识别' }} · {{ docflowResult.media_created ? '已新建' : '已匹配' }}</p></div></div>
            <div v-if="docflowResult.placement_record_ids?.length" class="docflow-summary-row"><span>点位记录 ID</span><div class="docflow-id-list"><code v-for="id in docflowResult.placement_record_ids" :key="id">{{ id }}</code></div></div>
          </section>
          <section class="docflow-section">
            <div class="docflow-section-heading"><div><h3>重复与冲突候选</h3><p>只有人工确认后才会建立跨文档关联，不会自动覆盖字段</p></div></div>
            <div v-for="candidate in docflowResult.candidates" :key="candidate.candidate_id" class="docflow-candidate">
              <div class="docflow-candidate-head"><div><el-tag :type="candidateType(candidate.candidate_type)" effect="plain">{{ candidateLabel(candidate.candidate_type) }}</el-tag><el-tag effect="plain">{{ candidateDecisionLabel(candidate.status) }}</el-tag><span>置信分 {{ Math.round((candidate.score || 0) * 100) }}%</span></div><div v-if="candidate.status === 'pending'" class="toolbar-actions"><el-button size="small" type="success" plain @click="decideDocflowCandidate(candidate, 'confirmed')">确认关联</el-button><el-button size="small" type="danger" plain @click="decideDocflowCandidate(candidate, 'rejected')">拒绝</el-button></div></div>
              <p>{{ candidate.reason }}</p>
              <small>匹配来源：{{ candidate.matched_filename }} · v{{ candidate.matched_version_number }} · {{ candidate.matched_document_id }}</small>
              <div v-for="(match, index) in candidate.details?.placements || []" :key="`${candidate.candidate_id}-${index}`" class="docflow-candidate-match">
                <strong>{{ match.new_placement_name || '未命名点位' }} ↔ {{ match.matched_placement_name || '未命名点位' }}</strong>
                <div v-for="difference in match.field_differences" :key="`${difference.field}-${difference.new_value}`" class="docflow-difference">
                  <b>{{ difference.field }}</b><span>新：{{ difference.new_value }} <small>{{ sourceSummary(difference.new_source) }}</small></span><span>已有：{{ difference.matched_value }} <small>{{ sourceSummary(difference.matched_source) }}</small></span>
                </div>
                <small v-if="match.new_only_fields?.length">新资料补充字段：{{ match.new_only_fields.join('、') }}</small><small v-if="match.matched_only_fields?.length">已有资料独有字段：{{ match.matched_only_fields.join('、') }}</small>
              </div>
            </div>
            <el-empty v-if="!docflowResult.candidates?.length" description="没有发现重复、近似或冲突候选" :image-size="48" />
          </section>
          <section class="docflow-section">
            <div class="docflow-section-heading"><div><h3>已确认的跨文档来源</h3><p>仅展示人工确认的媒体或点位关联</p></div><el-button text @click="loadDocflowRelationships(docflowResult.document_id)"><el-icon><Refresh /></el-icon>查询来源</el-button></div>
            <div v-for="item in docflowRelationshipRows" :key="item.relation_id" class="docflow-relation-row"><div><b>{{ item.new_filename }} · {{ item.new_placement_name || item.new_version_id }}</b><small>{{ item.new_document_id }} · {{ item.new_version_id }}</small><small>{{ sourceSummary(item.new_field_sources) }}</small></div><el-icon><ArrowRight /></el-icon><div><b>{{ item.matched_filename }} · {{ item.matched_placement_name || item.matched_version_id }}</b><small>{{ item.matched_document_id }} · {{ item.matched_version_id }}</small><small>{{ sourceSummary(item.matched_field_sources) }}</small></div></div>
            <el-empty v-if="docflowRelationshipDocumentId === docflowResult.document_id && !docflowRelationshipRows.length" description="该文档目前没有已确认的跨文档关联" :image-size="48" />
          </section>
          <section class="docflow-section">
            <div class="docflow-section-heading"><div><h3>粗提取字段</h3><p>只显示原件支持且通过引句核对的字段</p></div></div>
            <el-table :data="docflowResult.extracted_fields" empty-text="没有可核验的非空字段">
              <el-table-column prop="field" label="字段" width="180" />
              <el-table-column prop="value" label="内容" min-width="220" />
              <el-table-column prop="evidence" label="原件证据" min-width="300" />
            </el-table>
          </section>
          <section class="docflow-section">
            <div class="docflow-section-heading"><div><h3>联网补充字段</h3><p>仅显示存在真实页面证据的非空字段</p></div></div>
            <el-table :data="docflowResult.web_supplement_fields" empty-text="没有找到可核验的公开补充字段">
              <el-table-column prop="field" label="字段" width="180" />
              <el-table-column prop="value" label="内容" min-width="220" />
              <el-table-column label="来源网页" min-width="250"><template #default="{ row }"><a :href="row.source_url" target="_blank" rel="noreferrer">{{ row.source_title || row.source_url }}</a></template></el-table-column>
              <el-table-column prop="evidence" label="页面证据" min-width="280" />
            </el-table>
          </section>
          <section v-if="docflowResult.media_id" class="docflow-section">
            <div class="docflow-section-heading"><div><h3>媒体服务补充 JSON</h3><p>字段按媒体点位说明表返回；前端只显示有内容的字段</p></div><span v-if="docflowResult.archive_path" class="muted">{{ docflowResult.archive_path }}</span></div>
            <pre class="docflow-json">{{ JSON.stringify(docflowResult.supplement_json, null, 2) }}</pre>
          </section>
        </template>
      </section>

      <section v-else-if="activeView === 'documents'" class="view-content">
        <div class="toolbar">
          <div class="filter-group">
            <el-input v-model="documentDraft.search" clearable placeholder="搜索文件名或路径"><template #prefix><el-icon><Search /></el-icon></template></el-input>
            <el-select v-model="documentDraft.lifecycle" clearable placeholder="生命周期"><el-option label="活跃" value="active" /><el-option label="缺失" value="missing" /><el-option label="已软删除" value="deleted" /></el-select>
            <el-select v-model="documentDraft.label" clearable placeholder="维护标签"><el-option v-for="item in labelOptions" :key="item.key" :label="item.label" :value="item.key" /></el-select>
            <el-select v-model="documentDraft.category" clearable placeholder="文档分类"><el-option v-for="item in categories" :key="item.name" :label="item.name" :value="item.name" /></el-select>
            <el-button type="primary" @click="applyDocumentFilters"><el-icon><Search /></el-icon>搜索</el-button>
          </div>
          <div class="toolbar-actions"><el-button plain :disabled="!selectedDocuments.length || scanBusy" @click="scanSelectedDocuments"><el-icon><VideoPlay /></el-icon>扫描已选{{ selectedDocuments.length ? `（${selectedDocuments.length}）` : '' }}</el-button><el-button plain @click="purgeDeleted"><el-icon><Delete /></el-icon>清理过期软删除</el-button><el-button type="primary" @click="createDocument"><el-icon><Plus /></el-icon>新增文档</el-button></div>
        </div>
        <div class="table-panel">
          <el-table :data="documents.items" row-key="doc_id" empty-text="没有匹配的原始文档" @selection-change="handleDocumentSelection">
            <el-table-column type="selection" width="48" reserve-selection :selectable="(row) => row.lifecycle === 'active'" />
            <el-table-column label="文档" min-width="350"><template #default="{ row }"><div class="doc-cell"><div class="file-icon"><el-icon><Document /></el-icon></div><div><b>{{ row.name }}</b><small>{{ row.relative_path }} · v{{ row.version }}</small></div></div></template></el-table-column>
            <el-table-column label="分类" width="150"><template #default="{ row }"><el-tag effect="plain" size="small">{{ row.category }}</el-tag></template></el-table-column>
            <el-table-column label="维护标签" min-width="210"><template #default="{ row }"><div class="tag-stack"><el-tag v-for="label in (row.metadata.maintenance_labels || [])" :key="label" :type="labelType(label)" size="small" effect="light">{{ label }}</el-tag><el-tooltip v-if="row.metadata.maintenance_error" :content="row.metadata.maintenance_error" placement="top"><el-tag type="danger" size="small">查看失败原因</el-tag></el-tooltip><span v-if="!(row.metadata.maintenance_labels || []).length" class="muted">未扫描</span></div></template></el-table-column>
            <el-table-column label="状态" width="100"><template #default="{ row }"><el-tag :type="statusType(row.lifecycle)" size="small">{{ displayStatus(row.lifecycle) }}</el-tag></template></el-table-column>
            <el-table-column label="大小" width="100"><template #default="{ row }">{{ formatBytes(row.size_bytes) }}</template></el-table-column>
            <el-table-column label="操作" width="340" fixed="right"><template #default="{ row }"><el-button text type="primary" @click="openMaintenance(row)">详情</el-button><el-button text type="primary" :loading="scanningDocumentId === row.doc_id" :disabled="row.lifecycle !== 'active' || scanBusy" @click="scanDocument(row)">扫描</el-button><el-button text type="primary" :disabled="scanBusy" @click="showVersions(row)">版本</el-button><el-button text type="primary" :disabled="scanBusy" @click="editDocument(row)">编辑</el-button><el-button v-if="row.lifecycle === 'deleted'" text type="success" :disabled="scanBusy" @click="restoreDocument(row)">恢复</el-button><el-button v-else text type="danger" :disabled="scanBusy" @click="deleteDocument(row)">删除</el-button></template></el-table-column>
          </el-table>
          <div class="table-footer"><span>共 {{ documents.total }} 篇</span><el-pagination v-model:current-page="documentFilters.page" :page-size="documentFilters.page_size" :total="documents.total" layout="prev, pager, next" @current-change="loadDocuments" /></div>
        </div>
      </section>

      <section v-else-if="activeView === 'claims'" class="view-content">
        <div class="toolbar"><div><h2 class="records-title">录入记录</h2><p class="records-subtitle">查看文件进入知识库服务或媒体服务的处理结果 · 数据库 {{ docflowRecords.database || '读取中' }}</p></div><el-button text @click="loadDocflowRecords"><el-icon><Refresh /></el-icon>刷新记录</el-button></div>
        <div class="table-panel">
          <el-table :data="docflowRecords.items" row-key="job_id" empty-text="还没有录入处理记录">
            <el-table-column type="expand"><template #default="{ row }"><div class="docflow-record-details">
              <section><h3>粗提取字段</h3><div v-for="item in row.extraction_fields" :key="`${item.field}-${item.value}`" class="docflow-record-fact"><b>{{ item.field }}</b><span>{{ item.value }}</span><small>{{ item.evidence }}</small></div><p v-if="!row.extraction_fields?.length" class="muted">没有非空粗提取字段</p></section>
              <section><h3>联网补充字段</h3><div v-for="item in row.web_supplement_fields" :key="`${item.field}-${item.value}-${item.source_url}`" class="docflow-record-fact"><b>{{ item.field }}</b><span>{{ item.value }}</span><a :href="item.source_url" target="_blank" rel="noreferrer">{{ item.source_title || item.source_url }}</a><small>{{ item.evidence }}</small></div><p v-if="!row.web_supplement_fields?.length" class="muted">没有可核验的公开字段</p></section>
              <section v-if="row.media_id"><h3>媒体服务 JSON</h3><pre class="docflow-json">{{ JSON.stringify(row.supplement_json, null, 2) }}</pre></section>
              <section><h3>版本与关联</h3><div class="toolbar-actions"><el-button size="small" plain @click="showDocflowVersions(row)">版本历史 · v{{ row.version_number || '?' }}</el-button><el-button size="small" plain @click="loadDocflowRelationships(row.document_id)">查询已确认来源</el-button></div><div v-for="candidate in row.candidates || []" :key="candidate.candidate_id" class="docflow-candidate"><div class="docflow-candidate-head"><div><el-tag :type="candidateType(candidate.candidate_type)" effect="plain">{{ candidateLabel(candidate.candidate_type) }}</el-tag><el-tag effect="plain">{{ candidateDecisionLabel(candidate.status) }}</el-tag></div><div v-if="candidate.status === 'pending'" class="toolbar-actions"><el-button size="small" type="success" plain @click="decideDocflowCandidate(candidate, 'confirmed')">确认</el-button><el-button size="small" type="danger" plain @click="decideDocflowCandidate(candidate, 'rejected')">拒绝</el-button></div></div><p>{{ candidate.reason }}</p><small>{{ candidate.matched_filename }} · v{{ candidate.matched_version_number }} · {{ candidate.matched_document_id }}</small></div><template v-if="docflowRelationshipDocumentId === row.document_id"><div v-for="item in docflowRelationshipRows" :key="item.relation_id" class="docflow-relation-row"><span>{{ item.new_filename }} · {{ item.new_placement_name || item.new_version_id }}</span><el-icon><ArrowRight /></el-icon><span>{{ item.matched_filename }} · {{ item.matched_placement_name || item.matched_version_id }}</span></div><p v-if="!docflowRelationshipRows.length" class="muted">没有已确认的跨文档来源</p></template></section>
              <section><h3>服务目标与标识</h3><p>{{ row.route_targets.map(routeLabel).join(' + ') || '待确认' }}</p><p>文档 {{ row.document_id }} · 版本 {{ row.version_id }}</p><a v-if="row.tos_uri" :href="row.tos_uri">TOS 原件</a></section>
            </div></template></el-table-column>
            <el-table-column label="文件" min-width="280"><template #default="{ row }"><div class="doc-cell"><div class="file-icon"><el-icon><Document /></el-icon></div><div><b>{{ row.filename }}</b><small>{{ row.document_id }} · v{{ row.version_number || '?' }}{{ row.is_current ? ' 当前' : '' }} · {{ row.created_at }}</small></div></div></template></el-table-column>
            <el-table-column label="服务类型" width="180"><template #default="{ row }"><div class="tag-stack"><el-tag v-for="target in row.route_targets" :key="target" effect="plain" :type="target === 'media' ? 'success' : 'info'">{{ routeLabel(target) }}</el-tag></div></template></el-table-column>
            <el-table-column label="处理状态" min-width="220"><template #default="{ row }"><div class="tag-stack"><el-tag :type="processStatusType(row.extraction_status)" size="small" effect="plain">粗提取 {{ processStatusLabel(row.extraction_status) }}</el-tag><el-tag :type="processStatusType(row.web_research_status)" size="small" effect="plain">联网 {{ processStatusLabel(row.web_research_status) }}</el-tag><el-tag :type="processStatusType(row.tos_upload_status)" size="small" effect="plain">TOS {{ processStatusLabel(row.tos_upload_status) }}</el-tag></div></template></el-table-column>
            <el-table-column label="媒体" min-width="190"><template #default="{ row }"><span v-if="row.media_id">{{ row.media_name || '未命名媒体' }}</span><span v-if="row.media_id" class="block-muted">{{ row.media_id }}</span><span v-else class="muted">{{ row.route_targets.includes('knowledge_base') ? '知识库记录' : '未建立媒体记录' }}</span></template></el-table-column>
            <el-table-column label="结果" width="220"><template #default="{ row }"><el-button text type="primary" @click="showDocflowVersions(row)">版本历史</el-button><el-button v-if="row.archive_url" text type="primary" tag="a" :href="row.archive_url">下载媒体包</el-button><span v-else class="muted">无媒体包</span></template></el-table-column>
          </el-table>
          <div class="table-footer"><span>共 {{ docflowRecords.total }} 条</span><el-pagination v-model:current-page="docflowRecordPage" :page-size="docflowRecords.page_size" :total="docflowRecords.total" layout="prev, pager, next" @current-change="loadDocflowRecords" /></div>
        </div>
      </section>

      <section v-else class="view-content"><div class="toolbar"><div class="filter-group"><el-input v-model="reviewSearch" clearable placeholder="搜索冲突、文档或原文"><template #prefix><el-icon><Search /></el-icon></template></el-input><el-button type="primary" plain @click="loadReviews"><el-icon><Search /></el-icon>搜索</el-button></div><div class="queue-summary"><span>待处理</span><strong>{{ reviews.total }}</strong></div></div><div class="review-layout"><div class="review-list"><div v-for="item in reviews.items" :key="item.task_id" class="review-item" @click="openReview(item)"><div class="review-item-top"><el-tag type="danger" size="small">{{ item.proposed_relation === 'contradicts' ? '冲突' : item.proposed_relation === 'duplicate' ? '重复' : '低置信度' }}</el-tag><span>{{ item.created_at }}</span></div><h3>{{ item.new_document_title || '未命名文章' }}</h3><div class="evidence-pair"><div><small>新声明</small><p>{{ item.new_quote }}</p></div><div v-if="item.old_quote"><small>已有声明</small><p>{{ item.old_quote }}</p></div></div><div class="review-item-foot"><span>{{ item.new_document_title || '来源文章' }}</span><el-button text type="primary">查看原文并处理 <el-icon><ArrowRight /></el-icon></el-button></div></div><el-empty v-if="!reviews.items.length" description="当前没有待人工审批任务" /></div><aside class="review-aside"><div class="aside-kicker">人工审批工作台</div><h2>先看原文，再选标签</h2><p>系统只把低置信度、冲突和重复候选交给人工。选择结果会保存到文章标签，待删除文章会在下一轮扫描时软删除。</p><div class="aside-rule"></div><div class="aside-stat"><strong>{{ reviews.total }}</strong><span>待处理任务</span></div><el-button type="primary" plain @click="loadReviews">刷新队列</el-button></aside></div></section>
    </main>

    <el-dialog v-model="documentDialog" :title="documentDialogTitle" width="720px" destroy-on-close><el-form ref="documentFormRef" label-position="top"><el-form-item label="相对路径" required><el-input v-model="documentForm.relative_path" :disabled="Boolean(documentForm.doc_id)" placeholder="例如：行业新闻_文章标题.md（不写扩展名会自动补 .md）" /></el-form-item><el-form-item label="正文" required><el-input v-model="documentForm.content" type="textarea" :rows="16" placeholder="粘贴或输入 Markdown 原文" /></el-form-item></el-form><template #footer><el-button @click="documentDialog = false">取消</el-button><el-button type="primary" @click="saveDocument">保存文档</el-button></template></el-dialog>
    <el-dialog v-model="versionDialog" :title="`${versionDocument?.name || ''} · 版本历史`" width="680px"><el-table :data="versionRows" empty-text="没有版本记录"><el-table-column prop="version" label="版本" width="90"><template #default="{ row }"><el-tag :type="row.version === versionDocument?.version ? 'success' : 'info'">v{{ row.version }}{{ row.version === versionDocument?.version ? ' 当前' : '' }}</el-tag></template></el-table-column><el-table-column prop="created_at" label="创建时间" min-width="190" /><el-table-column prop="size_bytes" label="正文大小" width="110" /><el-table-column label="操作" width="110"><template #default="{ row }"><el-button text type="primary" :disabled="row.version === versionDocument?.version" @click="rollbackVersion(row)">回滚</el-button></template></el-table-column></el-table></el-dialog>
    <el-dialog v-model="docflowVersionDialog" :title="`${docflowVersionDocument?.filename || ''} · DocFlow 版本历史`" width="900px"><el-table :data="docflowVersionRows" row-key="version_id" empty-text="没有版本记录"><el-table-column label="版本" width="110"><template #default="{ row }"><el-tag :type="row.is_current ? 'success' : 'info'">v{{ row.version_number }}{{ row.is_current ? ' 当前' : '' }}</el-tag></template></el-table-column><el-table-column label="版本关系" min-width="210"><template #default="{ row }"><span>父版本 {{ row.parent_version_id || '无' }}</span><small v-if="row.restored_from_version_id" class="block-muted">恢复自 {{ row.restored_from_version_id }}</small></template></el-table-column><el-table-column label="原件 SHA-256" min-width="210"><template #default="{ row }"><code>{{ row.content_sha256 }}</code></template></el-table-column><el-table-column prop="created_at" label="创建时间" min-width="180" /><el-table-column label="操作" width="180"><template #default="{ row }"><el-button v-if="row.archive_url" text type="primary" tag="a" :href="row.archive_url">下载包</el-button><el-button text type="primary" :disabled="row.is_current" @click="rollbackDocflowVersion(row)">回滚</el-button></template></el-table-column></el-table></el-dialog>
    <el-dialog v-model="scanProgressVisible" title="维护扫描进度" width="520px" :close-on-click-modal="false" :close-on-press-escape="false" :show-close="!dashboard.scan?.running">
      <div class="scan-dialog-copy">{{ dashboard.scan?.run_type === 'batch_scan' ? '正在处理已选文档' : dashboard.scan?.run_type === 'document_scan' ? '正在处理单篇文档' : dashboard.scan?.run_type === 'full_scan' ? '正在执行全量维护' : '正在执行增量维护' }}</div>
      <el-progress :percentage="dashboard.scan?.percent || 0" :status="dashboard.scan?.status === 'failed' ? 'exception' : dashboard.scan?.running ? undefined : 'success'" :stroke-width="12" />
      <div class="scan-dialog-meta"><span>{{ dashboard.scan?.completed || 0 }} / {{ dashboard.scan?.total || 0 }} 篇</span><span>成功 {{ dashboard.scan?.succeeded || 0 }} · 失败 {{ dashboard.scan?.failed || 0 }}</span></div>
      <el-alert v-if="dashboard.scan?.error" :title="dashboard.scan.error" type="error" show-icon :closable="false" />
      <template #footer><el-button v-if="!dashboard.scan?.running" type="primary" @click="scanProgressVisible = false">关闭</el-button><span v-else class="scan-dialog-live">扫描进行中，页面会自动更新</span></template>
    </el-dialog>
    <el-drawer v-model="reviewDrawer" title="人工审批" size="640px"><template v-if="selectedReview"><div class="drawer-kicker">{{ selectedReview.proposed_relation === 'contradicts' ? '冲突候选' : selectedReview.proposed_relation === 'duplicate' ? '重复候选' : '低置信度声明' }} · 置信度 {{ Math.round((selectedReview.confidence || 0) * 100) }}%</div><h2>{{ selectedReview.new_document_title || '未命名文章' }}</h2><div class="drawer-section"><label>模型判断理由</label><p class="reason-copy">{{ selectedReview.reason || '模型未提供理由' }}</p></div><div class="drawer-section"><label>新文章原文</label><div class="source-content">{{ selectedReview.new_document_content || '暂无原文' }}</div></div><div class="drawer-section"><label>模型抽取的声明</label><blockquote>{{ selectedReview.new_quote }}</blockquote><p>{{ selectedReview.new_subject }} · {{ selectedReview.new_predicate }} · {{ selectedReview.new_object }}</p></div><div v-if="selectedReview.old_document_content" class="drawer-section"><label>对照文章：{{ selectedReview.old_document_title }}</label><div class="source-content">{{ selectedReview.old_document_content }}</div><blockquote>{{ selectedReview.old_quote }}</blockquote></div><div class="drawer-section"><label>选择文章最终标签</label><el-radio-group v-model="reviewLabel"><el-radio-button label="normal">正常</el-radio-button><el-radio-button label="conflict">冲突</el-radio-button><el-radio-button label="duplicate">重复</el-radio-button><el-radio-button label="superseded">已被更替</el-radio-button><el-radio-button label="to_delete">待删除</el-radio-button></el-radio-group></div><div class="drawer-actions"><el-button type="primary" @click="decideReview(selectedReview)">保存标签</el-button></div></template></el-drawer>
    <el-drawer v-model="maintenanceDrawer" :title="`${selectedMaintenance?.document || ''} · 语义维护详情`" size="700px"><template v-if="selectedMaintenance"><div class="drawer-kicker">语义差异证据</div><div class="tag-stack maintenance-drawer-tags"><el-tag v-for="label in selectedMaintenance.labels" :key="label" :type="labelType(label)" size="small">{{ label }}</el-tag><span v-if="!selectedMaintenance.items.length" class="muted">暂无关联关系</span></div><el-empty v-if="!selectedMaintenance.items.length" description="扫描后未发现冲突、重复或替代关系" /><div v-for="(item, index) in selectedMaintenance.items" :key="`${item.relation}-${index}`" class="drawer-section"><div class="evidence-heading"><el-tag :type="item.relation === 'contradicts' ? 'danger' : 'warning'" size="small">{{ item.label }}</el-tag><span v-if="item.review_status" class="muted">{{ item.review_status }}</span><span v-if="item.confidence !== null && item.confidence !== undefined" class="muted">置信度 {{ Math.round(item.confidence * 100) }}%</span></div><label>模型判断理由</label><p class="reason-copy">{{ item.review_reason || item.reason }}</p><div class="semantic-diff"><div><small>当前文章引用</small><blockquote>{{ item.source_quote || '暂无引用' }}</blockquote></div><div><small>关联文章：{{ item.related_title || '未找到标题' }}</small><blockquote>{{ item.related_quote || '暂无引用' }}</blockquote></div></div></div></template></el-drawer>
  </div>
</template>
