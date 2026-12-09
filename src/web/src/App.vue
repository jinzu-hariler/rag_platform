<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import TosStorage from './components/TosStorage.vue'
import KnowledgeCloud from './components/KnowledgeCloud.vue'
import ClaimManager from './components/ClaimManager.vue'
import { normalizeViewLocation } from './viewLocation.js'
import FileLibrary from './components/FileLibrary.vue'
import SmallBucketImport from './components/SmallBucketImport.vue'
import KnowledgeSyncRecords from './components/KnowledgeSyncRecords.vue'
import KnowledgeIdentityDialog from './components/KnowledgeIdentityDialog.vue'
import MediaHealthNotice from './components/MediaHealthNotice.vue'
import ReviewDiffPair from './components/ReviewDiffPair.vue'
import { apiFetch, apiUrl } from './api.js'
import UploadTasks from './components/UploadTasks.vue'

const tosStorage = ref(null)
const knowledgeCloud = ref(null)
const claimManager = ref(null)
const fileLibrary = ref(null)
const knowledgeIdentity = ref(null)
const libraryUploadTarget = ref(null)
const docflowVersionOptions = computed(() => {
  if (docflowTarget.value === 'both') return []
  const kind = docflowTarget.value === 'knowledge_base' ? 'knowledge_base' : 'media'
  const items = kind === 'knowledge_base'
    ? documents.value.items.filter(item => item.lifecycle === 'active').map(item => ({ document_id: item.doc_id, filename: item.name, version_number: item.version, current_version_id: `${item.doc_id}:v${item.version}` }))
    : [...docflowDocuments.value]
  if (libraryUploadTarget.value?.kind === kind && !items.some(item => item.document_id === libraryUploadTarget.value.document_id)) items.push(libraryUploadTarget.value)
  return items
})
const smallBucketImport = ref(null)

const allowedViews = ['dashboard', 'docflow', 'library', 'facts', 'reviews', 'deletions', 'knowledgeSync', 'tos']
function readView() {
  const url = new URL(location.href)
  if (normalizeViewLocation(url)) history.replaceState(null, '', url)
  const value = url.searchParams.get('view')
  return allowedViews.includes(value) ? value : 'docflow'
}
const activeView = ref(readView())
function restoreView() { activeView.value = readView(); if (activeView.value === 'knowledgeSync') loadKnowledgeSync().catch(err => { error.value = err.message }) }
const loading = ref(false)
const error = ref('')
const dashboard = ref({ categories: [], labels: [] })
const documents = ref({ items: [], total: 0 })
const reviews = ref({ items: [], total: 0 })
const categories = computed(() => dashboard.value.categories || [])

const documentFilters = reactive({ search: '', lifecycle: '', label: '', category: '', page: 1, page_size: 100 })
const documentDraft = reactive({ search: '', lifecycle: '', label: '', category: '' })
const reviewSearch = ref('')
const documentDialog = ref(false)
const documentDialogTitle = ref('新增原始文档')
const documentFormRef = ref()
const documentForm = reactive({ doc_id: '', relative_path: '', content: '', metadata: {} })
const reviewDrawer = ref(false)
const selectedReview = ref(null)
const reviewOriginalsOpen = ref(false)
const reviewSubmitting = ref(false)
const processRunning = ref(false)
const scanningDocumentId = ref('')
const selectedDocuments = ref([])
const scanProgressVisible = ref(false)
const scanPollBusy = ref(false)
const lastProcess = ref(null)
const versionDialog = ref(false)
const versionRows = ref([])
const versionDocument = ref(null)
const docflowFiles = ref([])
const docflowFile = computed(() => docflowFiles.value.length === 1 ? docflowFiles.value[0] : null)
const docflowBatch = ref([])
const docflowTarget = ref('auto')
const docflowMediaId = ref('')
const docflowRunning = ref(false)
const docflowResult = ref(null)
const docflowPreviewUrl = ref('')
const docflowProgress = ref({ stage: 'idle', label: '', percent: 0 })
const docflowRecords = ref({ items: [], total: 0, page: 1, page_size: 20, database: '' })
const docflowRecordPage = ref(1)
const docflowRecordFilters = reactive({ search: '', route_target: '', status: '', processing_status: '', created_from: '', created_to: '' })
const docflowDocuments = ref([])
const docflowEditDialog = ref(false)
const docflowEditRecord = ref(null)
const docflowEditContent = ref('')
const docflowEditKind = ref('source')
const docflowEditLoading = ref(false)
const docflowEditSaving = ref(false)
const docflowVersionTarget = ref('')
const docflowVersionDialog = ref(false)
const docflowVersionRows = ref([])
const docflowVersionDocument = ref(null)
const pendingDeleteRecords = ref({ items: [], total: 0 })
const knowledgeSync = ref({ latest_run: null, objects: [] })
const knowledgeSyncLoading = ref(false)
let knowledgeSyncSequence = 0
const kbSyncRunning = ref(false)
const groupedReviews = computed(() => {
  const groups = new Map()
  for (const item of reviews.value.items || []) {
    const pairKey = [reviewDocId(item, 'new') || reviewDocTitle(item, 'new'), reviewDocId(item, 'old') || reviewDocTitle(item, 'old')].sort().join('::')
    const groupKey = item.case_id || `${pairKey}::${reviewVersionId(item, 'new')}::${reviewVersionId(item, 'old')}`
    let group = groups.get(groupKey)
    if (!group) {
      group = {
        document_id: groupKey,
        items: [],
      }
      groups.set(groupKey, group)
    }
    group.items.push(item)
  }
  return [...groups.values()]
})
let scanPollTimer = null
let wasScanRunning = false

const navItems = [
  { key: 'dashboard', label: '总览', icon: 'Odometer', hint: '维护健康度' },
  { key: 'docflow', label: '文枢分流', icon: 'UploadFilled', hint: '路由与媒体资料包' },
  { key: 'library', label: '文件库', icon: 'Document', hint: '录入、健康与版本管理' },
  { key: 'facts', label: '事实声明', icon: 'Document', hint: '查询、编辑与恢复声明' },
  { key: 'reviews', label: '人工审批', icon: 'Warning', hint: '待处理队列' },
  { key: 'deletions', label: '待删除文件', icon: 'Delete', hint: '待删除与恢复保留' },
  { key: 'knowledgeSync', label: '知识库同步', icon: 'Upload', hint: '火山方舟同步状态' },
  { key: 'tos', label: '火山云存储', icon: 'Cloudy', hint: 'TOS 连接与文件增删改查' },
]

const viewMeta = computed(() => navItems.find((item) => item.key === activeView.value) || navItems[0])
const pendingCount = computed(() => groupedReviews.value.length)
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
  const response = await apiFetch(path, { cache: 'no-store', headers: { 'Content-Type': 'application/json', ...(options.headers || {}) }, ...options })
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(payload.detail || `请求失败（${response.status}）`)
  return payload
}

async function loadDashboard() { dashboard.value = await api('/api/dashboard') }
async function loadDocuments() {
  const query = new URLSearchParams(Object.entries(documentFilters).filter(([, value]) => value !== null && value !== undefined && value !== ''))
  documents.value = await api(`/api/documents?${query}`)
}
async function loadDocflowRecords() {
  const query = new URLSearchParams({
    page: String(docflowRecordPage.value),
    page_size: '100',
    ...Object.fromEntries(Object.entries(docflowRecordFilters).filter(([, value]) => value)),
  })
  docflowRecords.value = await api(`/api/docflow/records?${query}`)
}
async function loadPendingDeleteRecords() {
  const result = await api('/api/docflow/records?status=pending_delete&page=1&page_size=100')
  pendingDeleteRecords.value = { ...result, items: (result.items || []).filter((item) => item.record_state === 'pending_delete') }
}
async function loadKnowledgeSync() {
  const sequence = ++knowledgeSyncSequence
  knowledgeSyncLoading.value = true
  try {
    const result = await api(`/api/docflow/knowledge-sync?verify_cloud=${activeView.value === 'knowledgeSync'}`)
    if (sequence === knowledgeSyncSequence) knowledgeSync.value = result
  } finally { if (sequence === knowledgeSyncSequence) knowledgeSyncLoading.value = false }
}
async function runKnowledgeSync() {
  kbSyncRunning.value = true
  try {
    const result = await api('/api/docflow/knowledge-sync', { method: 'POST' })
    if (result.failed) ElMessage.warning('部分文档同步失败，请查看同步记录')
    else if (!result.eligible) ElMessage.info('本地没有通过维护门禁的待发布文档，本次未发布任何文件')
    else ElMessage.success('知识库同步完成')
    await loadKnowledgeSync()
    await knowledgeCloud.value?.reload()
  } catch (err) { ElMessage.error(err.message) }
  finally { kbSyncRunning.value = false }
}
async function loadDocflowDocuments() {
  docflowDocuments.value = (await api('/api/docflow/documents')).items
}
async function loadReviews() {
  reviews.value = await api(`/api/reviews?status=pending&search=${encodeURIComponent(reviewSearch.value)}`)
}
async function pollScan() {
  if (scanPollBusy.value) return
  scanPollBusy.value = true
  try {
    const state = await api('/api/scan/status')
    dashboard.value = { ...dashboard.value, scan: state }
    const running = Boolean(dashboard.value.scan?.running)
    if (wasScanRunning && !running) await Promise.all([loadDashboard(), loadDocuments(), claimManager.value?.reload(), loadReviews(), loadKnowledgeSync(), fileLibrary.value?.reload()])
    wasScanRunning = running
  } catch (err) { error.value = err.message }
  finally { scanPollBusy.value = false }
}
async function refreshAll() {
  loading.value = true
  error.value = ''
  try { await Promise.all([loadDashboard(), loadDocuments(), claimManager.value?.reload(), loadReviews(), loadDocflowRecords(), loadDocflowDocuments(), loadPendingDeleteRecords(), loadKnowledgeSync(), fileLibrary.value?.reload()]) }
  catch (err) { error.value = err.message }
  finally { loading.value = false }
}
function switchView(view) {
  activeView.value = view
  const url = new URL(location.href)
  url.searchParams.set('view', view)
  history.pushState(null, '', url)
  if (view === 'knowledgeSync') loadKnowledgeSync().catch(err => { error.value = err.message })
}
function openMediaPackages() {
  const url = new URL(location.href)
  url.searchParams.set('library_kind', 'media_packages')
  url.searchParams.delete('library_deleted'); url.searchParams.delete('library_doc'); url.searchParams.delete('library_version')
  history.replaceState(null, '', url)
  switchView('library')
}
async function refreshCurrentView() {
  loading.value = true
  error.value = ''
  try {
    if (activeView.value === 'facts') {
      await claimManager.value?.reload()
    } else if (activeView.value === 'library') {
      await fileLibrary.value?.reload()
    } else if (activeView.value === 'docflow') {
      await Promise.all([loadDocflowRecords(), loadDocflowDocuments(), loadDocuments(), loadPendingDeleteRecords()])
    } else if (activeView.value === 'reviews') {
      await loadReviews()
    } else if (activeView.value === 'deletions') {
      await loadPendingDeleteRecords()
    } else if (activeView.value === 'knowledgeSync') {
      await Promise.all([loadKnowledgeSync(), knowledgeCloud.value?.reload(), smallBucketImport.value?.reload()])
    } else if (activeView.value === 'tos') {
      await tosStorage.value?.reload()
    } else {
      await Promise.all([loadDashboard(), loadDocuments(), loadPendingDeleteRecords()])
    }
  } catch (err) { error.value = err.message }
  finally { loading.value = false }
}
function startLibraryUpload(group = null) {
  libraryUploadTarget.value = group ? { kind: group.kind, document_id: group.document_id, filename: group.title, version_number: group.current.version_number, current_version_id: group.current.version_id } : null
  docflowVersionTarget.value = group?.document_id || ''
  docflowTarget.value = group?.kind || 'auto'
  docflowFiles.value = []
  docflowBatch.value = []
  docflowResult.value = null
  if (docflowPreviewUrl.value) URL.revokeObjectURL(docflowPreviewUrl.value)
  docflowPreviewUrl.value = ''
  switchView('docflow')
  if (group) ElMessage.info('已选中此文档：相同内容复用原版本，内容有变化才追加版本；允许更换文件名')
}
function selectDocflowFile(event) {
  const files = Array.from(event.target.files || [])
  event.target.value = ''
  if (!files.length) return
  // A version choice belongs to one upload, never to subsequent files.
  if (docflowFiles.value.length || files.length > 1) clearUploadVersion()
  docflowFiles.value = files
  docflowBatch.value = []
  docflowResult.value = null
  const file = docflowFile.value
  if (!docflowVersionTarget.value) {
    const extensions = files.map(item => item.name.split('.').pop().toLowerCase())
    if (extensions.every(ext => ['md', 'txt', 'doc', 'docx'].includes(ext))) docflowTarget.value = 'knowledge_base'
    else if (extensions.every(ext => ['pdf', 'png', 'jpg', 'jpeg', 'webp', 'bmp'].includes(ext))) docflowTarget.value = 'media'
    else if (files.length > 1) docflowTarget.value = 'auto'
  }
  if (docflowPreviewUrl.value) URL.revokeObjectURL(docflowPreviewUrl.value)
  docflowPreviewUrl.value = file && file.type.startsWith('image/') ? URL.createObjectURL(file) : ''
}
function clearUploadVersion() {
  docflowVersionTarget.value = ''
  libraryUploadTarget.value = null
}
function changeUploadRoute() {
  clearUploadVersion()
}
async function processDocflowFile(file, { target, mediaId = '', documentId = '', expectedVersion = '' }, onProgress = null) {
  const reportProgress = progress => {
    docflowProgress.value = progress
    onProgress?.(progress)
  }
  reportProgress({ stage: 'queued', label: '已进入处理队列', percent: 1 })
  let versionTarget = documentId
  let expectedVersionId = expectedVersion
  let knowledgeAsIndependent = false
  const buildForm = () => {
    const form = new FormData()
    form.append('file', file)
    form.append('target', target)
    if (mediaId) form.append('media_id', mediaId)
    if (versionTarget) form.append('version_of_document_id', versionTarget)
    if (knowledgeAsIndependent) form.append('knowledge_as_independent', 'true')
    if (expectedVersionId) form.append('expected_version_id', expectedVersionId)
    return form
  }
  const upload = (form, url = '/api/docflow/jobs/async') => new Promise((resolve, reject) => {
    const request = new XMLHttpRequest()
    request.open('POST', apiUrl(url))
    request.responseType = 'json'
    request.upload.addEventListener('progress', (event) => {
      const percent = event.lengthComputable ? Math.round((event.loaded / event.total) * 12) : 5
      reportProgress({ stage: 'uploading', label: '正在上传文件', percent: Math.max(2, percent) })
    })
    request.addEventListener('load', () => {
      const result = request.response || {}
      if (request.status < 200 || request.status >= 300) {
        const failure = new Error(typeof result.detail === 'string' ? result.detail : result.detail?.message || `请求失败（${request.status}）`)
        failure.status = request.status
        failure.payload = result.detail
        reject(failure)
      } else resolve(result)
    })
    request.addEventListener('error', () => reject(new Error('文件上传连接失败')))
    request.addEventListener('abort', () => reject(new Error('文件上传已取消')))
    request.send(form)
  })
  let job
  try {
    job = await upload(buildForm())
  } catch (err) {
    if (err.status === 409 && err.payload?.code === 'knowledge_identity_choice') {
      const choice = await knowledgeIdentity.value.choose(err.payload)
      if (!choice) throw 'cancel'
      knowledgeAsIndependent = choice.independent === true
      versionTarget = knowledgeAsIndependent ? '' : choice.document_id || ''
      expectedVersionId = knowledgeAsIndependent ? '' : choice.expected_version_id || ''
      job = await upload(buildForm())
    } else if (err.status === 409 && err.payload?.code === 'cloud_assets_missing' && err.payload.document_id) {
      await ElMessageBox.confirm(err.message, '云端资产缺失，是否补传？',
        { type: 'warning', confirmButtonText: '补传云端（不新增版本）', cancelButtonText: '取消' })
      const form = new FormData()
      form.append('file', file)
      reportProgress({ stage: 'restoring', label: '正在补传原版本云端资产', percent: 50 })
      const result = await upload(form, `/api/docflow/documents/${encodeURIComponent(err.payload.document_id)}/versions/${encodeURIComponent(err.payload.version_id)}/restore-cloud`)
      job = { status: 'completed', result }
    } else throw err
  }
  if (job.status === 'completed' && job.result) return normalizeDocflowResult(job.result)
  const jobId = job.job_id
  while (job.status === 'queued' || job.status === 'running') {
    await new Promise((resolve) => window.setTimeout(resolve, 700))
    job = await api(`/api/docflow/jobs/${encodeURIComponent(jobId)}`)
    if (job.progress) reportProgress(job.progress)
  }
  if (job.status !== 'completed') throw new Error(job.error || '文件处理失败')
  reportProgress(job.progress || { stage: 'completed', label: '处理完成', percent: 100 })
  return normalizeDocflowResult(job.result)
}
function uploadResultState(result) {
  if (result.reused_existing_version) return { type: 'info', message: `已复用 v${result.version_number}，未新增版本` }
  if (result.processing.extraction.status === 'failed') return { type: 'warning', message: '已录入，粗提取失败' }
  if (result.health_check?.pending_review_count) return { type: 'warning', message: `已完成上传检查，${result.health_check.pending_review_count} 项待人工审核` }
  if (result.health_check?.duplicate) return { type: 'warning', message: '检查发现重复内容，已阻止发布' }
  if (result.health_check?.status === 'completed') return { type: 'success', message: '已完成上传与冲突检查' }
  if (result.scan?.mode === 'awaiting_manual_scan') return { type: 'success', message: '已录入，等待健康扫描' }
  if (result.created_new_version === false) return { type: 'success', message: '云端资产已恢复，版本号保持不变' }
  return { type: 'success', message: '处理完成' }
}
async function submitDocflow() {
  const files = [...docflowFiles.value]
  if (!files.length) return ElMessage.warning('请先选择文件')
  const batch = files.length > 1
  const documentId = batch ? '' : docflowVersionTarget.value
  const options = {
    target: docflowTarget.value,
    documentId,
    expectedVersion: docflowVersionOptions.value.find(item => item.document_id === documentId)?.current_version_id,
    mediaId: batch ? '' : docflowMediaId.value.trim(),
  }
  docflowRunning.value = true
  docflowResult.value = null
  docflowBatch.value = batch ? files.map(file => ({ name: file.name, type: 'info', message: '等待处理', result: null })) : []
  let completed = 0
  let nextIndex = 0
  const uploadOne = async index => {
    const file = files[index]
    const row = docflowBatch.value[index]
    if (row) row.message = '上传中'
    const update = progress => {
      if (row) {
        row.progress = progress.percent || 0
        row.message = progress.label || '处理中'
      }
    }
    try {
      const result = await processDocflowFile(file, options, update)
      const state = uploadResultState(result)
      completed++
      if (!docflowResult.value) docflowResult.value = result
      if (row) Object.assign(row, state, { result, progress: 100 })
      else ElMessage({ type: state.type, message: state.message })
    } catch (err) {
      const cancelled = err === 'cancel' || err === 'close'
      if (row) Object.assign(row, { type: cancelled ? 'info' : 'danger', message: cancelled ? '已取消' : err.message || '处理失败' })
      else if (!cancelled) ElMessage.error(err.message || '处理失败')
    }
  }
  const worker = async () => {
    while (true) {
      const index = nextIndex++
      if (index >= files.length) return
      await uploadOne(index)
    }
  }
  try {
    await Promise.all(Array.from({ length: Math.min(3, files.length) }, () => worker()))
    if (!completed) return
    clearUploadVersion()
    await Promise.all([
      loadDocflowRecords(), loadDocflowDocuments(), loadPendingDeleteRecords(),
      loadDocuments(), loadReviews(), loadKnowledgeSync(),
    ])
  } catch (err) {
    if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message || '处理失败')
  }
  finally { docflowRunning.value = false }
}
function normalizeDocflowResult(result) {
  const value = result && typeof result === 'object' ? result : {}
  const route = value.route && typeof value.route === 'object' ? value.route : {}
  const processing = value.processing && typeof value.processing === 'object' ? value.processing : {}
  return {
    ...value,
    route: {
      ...route,
      targets: Array.isArray(route.targets) ? route.targets : [],
      reason: Array.isArray(route.reason) ? route.reason : route.reason ? [String(route.reason)] : [],
    },
    processing: {
      ...processing,
      extraction: { status: 'not_applicable', ...(processing.extraction || {}) },
      web_research: { status: 'not_applicable', ...(processing.web_research || {}) },
      tos_upload: { status: 'not_applicable', ...(processing.tos_upload || {}) },
    },
    extracted_fields: Array.isArray(value.extracted_fields) ? value.extracted_fields : [],
  }
}
function routeLabel(target) { return ({ media: '媒体服务', knowledge_base: '知识库' })[target] || target }
function processStatusType(status) { return ['succeeded', 'succeeded_no_fields', 'uploaded', 'reused', 'unchanged'].includes(status) ? 'success' : ['failed', 'llm_failed'].includes(status) ? 'danger' : 'warning' }
function webResearchStatusLabel(status) {
  return ['succeeded', 'succeeded_no_fields', 'no_results', 'no_pages'].includes(status) ? '已搜索' : processStatusLabel(status)
}
function processStatusLabel(status) {
  if (status === 'reused') return '复用已有结果'
  if (status === 'unchanged') return '保持不变'
  return ({ succeeded: '成功', succeeded_no_fields: '已搜索', no_results: '已搜索', no_pages: '已搜索', failed: '失败', llm_failed: 'LLM 处理失败', llm_unavailable: 'LLM 未配置', not_applicable: '不适用', skipped_extraction_failed: '粗提取失败，已跳过', empty: '未提取到文本', uploaded: '已上传', uploading: '后台上传中', skipped: '未配置', unavailable: 'SDK 不可用', normal: '正常', conflict: '冲突待审', duplicate: '重复待处理', superseded: '已被更替', pending_review: '待人工审批', unscanned: '未扫描', queued: '等待扫描', scan_error: '扫描失败', to_delete: '待删除' })[status] || status || '未知'
}
function recordStateLabel(state) {
  return ({ active: '正常', processed: '已处理', pending_delete: '待删除', deleted: '已删除', pending_review: '待人工审批', purged: '已清理' })[state] || state || '正常'
}
function recordStateType(state) {
  return ({ active: 'success', processed: 'info', pending_delete: 'warning', deleted: 'danger', pending_review: 'warning' })[state] || 'info'
}
function resolutionStatusLabel(status) {
  return ({ agent_processed: '已处理', human_processed: '已人工处理' })[status] || ''
}
function resolutionStatusType(status) {
  return status === 'human_processed' ? 'success' : 'info'
}
function syncStatusLabel(status) {
  return ({
    running: '同步中',
    failed: '失败', partial: '部分成功', completed: '已完成', skipped: '已跳过',
  })[status] || status || '未知'
}
function syncStatusType(status) {
  return ({
    running: 'warning', failed: 'danger',
    partial: 'warning', completed: 'success', skipped: 'info',
  })[status] || 'info'
}
async function deleteDocflowJobs(rows) {
  const knowledgeDocument = (rows || []).find((row) => row.record_source === 'knowledge_base')?.knowledge_document
  if (knowledgeDocument) return deleteDocument(knowledgeDocument)
  const jobIds = (rows || []).map((row) => typeof row === 'string' ? row : row.job_id).filter(Boolean)
  if (!jobIds.length) return ElMessage.warning('请先选择录入记录')
  try {
    await ElMessageBox.confirm(`将 ${jobIds.length} 条录入记录移入待删除队列，保留 3 天。之后原件还会保留 15 天供手动恢复。`, '移入待删除队列', { type: 'warning', confirmButtonText: '移入队列', cancelButtonText: '取消' })
    const result = await api('/api/docflow/records', { method: 'DELETE', body: JSON.stringify({ job_ids: jobIds }) })
    await Promise.all([loadDocflowRecords(), loadDocflowDocuments(), loadPendingDeleteRecords(), fileLibrary.value?.reload()])
    if (result.errors?.length) ElMessage.error(`已删除 ${result.deleted} 条，${result.errors.length} 条失败：${result.errors.join('；')}`)
    else ElMessage.success(`已将 ${result.deleted} 条记录移入待删除队列`)
  } catch (err) { if (err !== 'cancel') ElMessage.error(err.message || '删除失败') }
}
async function copyTosUri(uri) {
  try {
    await navigator.clipboard.writeText(uri)
    ElMessage.success('TOS 对象地址已复制')
  } catch { ElMessage.error('复制失败，请手动复制对象地址') }
}
function downloadDocflowArchive() {
  if (docflowResult.value?.archive_url) window.location.assign(apiUrl(docflowResult.value.archive_url))
}
async function softDeletePendingRecord(row) {
  try {
    await ElMessageBox.confirm(
      `删除“${row.filename}”后，它会从待删除队列和录入记录中隐藏。TOS 原件还会保留 15 天，便于手动恢复。`,
      '删除待删除文件',
      { type: 'warning', confirmButtonText: '删除并隐藏', cancelButtonText: '取消' },
    )
    const result = await api('/api/docflow/records/soft-delete', {
      method: 'POST', body: JSON.stringify({ job_ids: [row.job_id] }),
    })
    await Promise.all([loadDocflowRecords(), loadPendingDeleteRecords(), loadDocflowDocuments()])
    if (result.errors?.length) ElMessage.error(result.errors.join('；'))
    else ElMessage.success('文件已隐藏，TOS 原件仍保留')
  } catch (err) { if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message || '删除失败') }
}
async function showDocflowVersions(document) {
  if (document.record_source === 'knowledge_base') return showVersions(document.knowledge_document)
  try {
    docflowVersionDocument.value = document
    docflowVersionRows.value = (await api(`/api/docflow/documents/${encodeURIComponent(document.document_id)}/versions`)).items
    docflowVersionDialog.value = true
  } catch (err) { ElMessage.error(err.message || '读取版本历史失败') }
}
async function editDocflowRecord(row) {
  if (row.record_source === 'knowledge_base') return editDocument(row.knowledge_document)
  const extension = String(row.filename || '').split('.').pop().toLowerCase()
  const isProcessedFormat = ['pdf', 'png', 'jpg', 'jpeg', 'webp', 'bmp'].includes(extension)
  if (!['md', 'txt'].includes(extension) && !isProcessedFormat) {
    await ElMessageBox.alert('目前仅支持编辑 Markdown、TXT，以及 PDF/图片转换后的 Markdown。', '暂不支持该格式', { type: 'info', confirmButtonText: '知道了' })
    return
  }
  if (!row.is_current) {
    ElMessage.warning('请从当前版本记录进入在线编辑')
    return
  }
  docflowEditLoading.value = true
  try {
    const detail = await api(`/api/docflow/documents/${encodeURIComponent(row.document_id)}/versions/${encodeURIComponent(row.version_id)}/content`)
    docflowEditRecord.value = row
    docflowEditKind.value = isProcessedFormat ? 'processed_markdown' : 'source'
    docflowEditContent.value = isProcessedFormat
      ? (detail.processed_markdown ?? detail.content ?? '')
      : (detail.content || '')
    if (isProcessedFormat && !docflowEditContent.value) {
      throw new Error('该版本没有可编辑的处理后 Markdown')
    }
    docflowEditDialog.value = true
  } catch (err) { ElMessage.error(err.message || '读取文件内容失败') }
  finally { docflowEditLoading.value = false }
}
async function saveDocflowEdit() {
  if (!docflowEditRecord.value) return
  docflowEditSaving.value = true
  try {
    await api(`/api/docflow/documents/${encodeURIComponent(docflowEditRecord.value.document_id)}/versions/${encodeURIComponent(docflowEditRecord.value.version_id)}/content`, {
      method: 'PUT', body: JSON.stringify({ content: docflowEditContent.value }),
    })
    docflowEditDialog.value = false
    await Promise.all([loadDocflowRecords(), loadDocflowDocuments(), loadPendingDeleteRecords(), fileLibrary.value?.reload()])
    ElMessage.success(docflowEditKind.value === 'processed_markdown' ? '处理后 Markdown 已保存为新版本' : '已保存为新版本')
  } catch (err) { ElMessage.error(err.message || '保存失败') }
  finally { docflowEditSaving.value = false }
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
function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}
function statusType(status) {
  return { active: 'success', historical: 'info', superseded: 'warning', retracted: 'danger', verified: 'success', contested: 'danger', unverified: 'warning', pending_review: 'warning' }[status] || 'info'
}
function maintenanceStatusType(status) {
  return { normal: 'success', conflict: 'danger', scan_error: 'danger', duplicate: 'warning', superseded: 'warning', pending_review: 'warning', unscanned: 'info', to_delete: 'warning' }[status] || 'info'
}
function currentDocumentVersion(row) { return (row.versions || []).find((version) => version.is_current) }
function labelType(label) { return ['冲突', '扫描失败'].includes(label) ? 'danger' : ['重复', '已被更替', '待删除', '未扫描', '待人工审批'].includes(label) ? 'warning' : 'info' }
function displayStatus(status) { return { active: '活跃', missing: '缺失', deleted: '已软删除', historical: '历史', superseded: '已被更替', retracted: '已撤回', verified: '已核验', contested: '已争议', unverified: '未核验' }[status] || status }
function reviewConfidencePercent(value) {
  const numeric = Number(value)
  return Number.isFinite(numeric) ? Math.round(numeric * 100) : 0
}
function reviewDocId(item, side) { return item[`${side}_doc_id`] || item[`${side}_document_id`] || '' }
function reviewItemKey(item) { return item.task_id || item.case_id || item.candidate_id || `${reviewDocId(item, 'new')}:${reviewVersionId(item, 'new')}:${reviewDocId(item, 'old')}:${reviewVersionId(item, 'old')}` }
function reviewDocTitle(item, side) { return item[`${side}_document_title`] || item[`${side}_document_name`] || item[`${side}_name`] || '' }
function reviewVersionId(item, side) { return item[`${side}_version_id`] || item[`${side}_version`] || '' }
function reviewVersionLabel(item, side) {
  const number = item[`${side}_version_number`]
  const versionId = reviewVersionId(item, side)
  return number ? `v${number}` : versionId ? `· ${String(versionId).slice(-8)}` : ''
}
function reviewDocumentLabel(item, side) {
  const title = reviewDocTitle(item, side) || reviewDocId(item, side) || '未命名文章'
  const version = reviewVersionLabel(item, side)
  return version ? `${title} · ${version}` : title
}
function reviewContent(item, side) {
  const content = item[`${side}_document_content`] || item[`${side}_content`] || ''
  if (content.trimStart().startsWith('{')) {
    try {
      const { markdown } = JSON.parse(content)
      if (typeof markdown === 'string') return markdown
    } catch { /* The original can also be plain text that starts with a brace. */ }
  }
  return content
}
function reviewQuote(item, side) { return item[`${side}_quote`] || item[`${side}_evidence`] || '' }
function openReview(item) {
  selectedReview.value = item
  reviewOriginalsOpen.value = false
  reviewDrawer.value = true
}
function quoteSegments(content, quote) {
  const source = String(content || '')
  const needle = String(quote || '').trim()
  if (!needle) return [{ text: source, highlighted: false }]
  const index = source.indexOf(needle)
  if (index < 0) return [{ text: source, highlighted: false }]
  return [
    { text: source.slice(0, index), highlighted: false },
    { text: source.slice(index, index + needle.length), highlighted: true },
    { text: source.slice(index + needle.length), highlighted: false },
  ].filter((segment) => segment.text)
}
async function decideReview(item, decision) {
  if (reviewSubmitting.value) return
  if (item.task_type !== 'docflow_health' && scanBusy.value) {
    ElMessage.warning('知识库正在扫描，请等待扫描完成后重新提交审批')
    return
  }
  reviewSubmitting.value = true
  try {
    const keepBoth = decision === 'keep_both'
    const keepNew = decision === 'keep_new'
    const mediaRevision = item.task_type === 'docflow_health' && reviewDocId(item, 'new') === reviewDocId(item, 'old')
    const keepTitle = reviewDocumentLabel(item, keepNew ? 'new' : 'old')
    await ElMessageBox.confirm(
      mediaRevision ? (keepNew ? '确认使用新版本？历史版本及其媒体包全部保留；其他待审冲突仍须处理。' : '将从旧版本创建一个恢复版本，保留所有历史，不删除整份文件。其他待审冲突仍须处理。') : keepBoth ? '确认两份内容均需保留？将关闭这对文件的冲突提醒，不合并、删除或撤回任一方。' : `保留“${keepTitle || '所选文章'}”并将另一方移入软删除。${reviewDocId(item, 'new') && reviewDocId(item, 'new') === reviewDocId(item, 'old') ? '两者属于同一逻辑文档，只会撤回败方版本参与维护，不会删除整篇文章。' : ''}`,
      '确认处理冲突案例',
      { type: 'warning', confirmButtonText: keepBoth ? '两份都保留' : '确认保留', cancelButtonText: '返回' },
    )
    if (item.task_type === 'docflow_health') {
      const preferredDocumentId = reviewDocId(item, keepNew ? 'new' : 'old')
      if (!item.candidate_id || (!keepBoth && !preferredDocumentId)) throw new Error('媒体审批任务缺少候选或文档标识')
      await api(`/api/docflow/health-tasks/${encodeURIComponent(item.candidate_id)}/decision`, {
        method: 'POST',
        body: JSON.stringify(keepBoth ? { decision: 'keep_both' } : { preferred_document_id: preferredDocumentId, preferred_version_id: reviewVersionId(item, keepNew ? 'new' : 'old') }),
      })
    } else {
      await api(`/api/reviews/${encodeURIComponent(item.case_id || item.task_id)}/decision`, {
        method: 'POST',
        body: JSON.stringify({ decision }),
      })
    }
    ElMessage.success(keepBoth ? '已保留两份内容' : `已保留“${keepTitle || '所选文章'}”`)
    reviewDrawer.value = false
    await Promise.all([refreshAll(), loadReviews()])
  } catch (err) {
    if (err !== 'cancel' && err !== 'close') {
      ElMessage.error(err.message || '审批失败')
      await Promise.allSettled([loadDashboard(), loadReviews()])
    }
  } finally { reviewSubmitting.value = false }
}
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
function handleDocumentSelection(rows) {
  const visibleIds = new Set(documents.value.items.map((item) => item.doc_id))
  selectedDocuments.value = [
    ...selectedDocuments.value.filter((item) => !visibleIds.has(item.doc_id)),
    ...rows,
  ]
}
async function openScanProgress() {
  scanProgressVisible.value = true
  await pollScan()
}
async function scanDocument(record) {
  scanningDocumentId.value = record.doc_id
  try {
    const result = await api(`/api/documents/${encodeURIComponent(record.doc_id)}/scan`, { method: 'POST' })
    if (result.mode === 'already_scanned') {
      ElMessage.info(`“${record.name}”当前版本已经扫描完成`)
      return result
    }
    if (result.mode !== 'scan_running') ElMessage.success(`“${record.name}”已开始扫描`)
    wasScanRunning = true
    await openScanProgress()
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
    if (result.mode === 'already_scanned') return ElMessage.info('所选文档的当前版本已经扫描完成')
    if (result.mode !== 'scan_running') ElMessage.success(`已加入 ${result.queued} 篇文档的批量扫描`)
    wasScanRunning = true
    await openScanProgress()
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
    wasScanRunning = true
    await openScanProgress()
  }
  catch (err) { ElMessage.error(err.message) }
  finally { processRunning.value = false }
}
function applyDocumentFilters() { Object.assign(documentFilters, { search: documentDraft.search || '', lifecycle: documentDraft.lifecycle || '', label: documentDraft.label || '', category: documentDraft.category || '', page: 1 }); loadDocuments() }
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
  window.addEventListener('popstate', restoreView)
  await refreshAll()
  wasScanRunning = Boolean(dashboard.value.scan?.running)
  scanPollTimer = window.setInterval(() => {
    if (dashboard.value.scan?.running || scanProgressVisible.value) pollScan()
  }, 700)
})
onUnmounted(() => {
  window.removeEventListener('popstate', restoreView)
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
      <div class="rail-footer"><div class="connection-dot"></div><div><b>文档管理工作台</b><small>{{ docflowRecords.database ? '数据库已连接' : '数据库连接中' }} · TOS 云存储</small></div></div>
    </aside>

    <main class="main-stage" tabindex="-1" aria-label="工作区内容">
      <header class="topbar"><div><div class="eyebrow">{{ activeView === 'docflow' ? 'DOCFLOW / ROUTING OPS' : 'SCREEN / KNOWLEDGE OPS' }}</div><h1>{{ viewMeta.label }}</h1><p>{{ viewMeta.hint }} · {{ new Date().toLocaleDateString('zh-CN') }} <el-tag v-if="dashboard.scan?.running" type="warning" size="small" effect="plain" class="scan-badge">后台{{ dashboard.scan.run_type === 'incremental_scan' ? '增量' : dashboard.scan.run_type === 'document_scan' ? '单篇' : dashboard.scan.run_type === 'batch_scan' ? '批量' : '全量' }}扫描中 {{ dashboard.scan.percent || 0 }}%</el-tag><el-tag v-else-if="dashboard.scan?.status === 'interrupted'" type="danger" size="small" effect="plain" class="scan-badge">上次扫描已中断</el-tag></p></div><div class="top-actions"><el-button v-if="dashboard.scan?.run_id" plain @click="openScanProgress"><el-icon><View /></el-icon>{{ dashboard.scan.running ? '查看扫描进度' : '最近扫描' }}</el-button><el-button circle text :loading="loading" @click="refreshCurrentView" title="刷新当前页面"><el-icon><Refresh /></el-icon></el-button><template v-if="!['docflow', 'library', 'deletions', 'tos'].includes(activeView)"><el-button plain :loading="processRunning" @click="runProcess(true)"><el-icon><Finished /></el-icon>全量扫描</el-button><el-button type="primary" :loading="processRunning" @click="runProcess(false)"><el-icon><VideoPlay /></el-icon>增量扫描</el-button></template></div></header>
      <el-alert v-if="error" :title="error" type="error" show-icon closable @close="error = ''" class="page-alert" />

      <section v-if="activeView === 'dashboard'" class="view-content dashboard-view">
        <div class="metric-grid">
          <div class="metric-panel accent-blue"><div class="metric-label">原始文档</div><strong>{{ dashboard.documents_total || 0 }}</strong><span>活跃 {{ dashboard.active_documents || 0 }} · 缺失 {{ dashboard.missing_documents || 0 }}</span></div>
          <div class="metric-panel accent-orange" role="link" tabindex="0" style="cursor:pointer" @click="switchView('facts')" @keydown.enter="switchView('facts')"><div class="metric-label">事实声明 ↗</div><strong>{{ dashboard.claims_total || 0 }}</strong><span>已核验 {{ dashboard.verified_claims || 0 }} · 争议 {{ dashboard.contested_claims || 0 }}</span></div>
          <div class="metric-panel accent-red clickable" @click="switchView('deletions')"><div class="metric-label">待删除文件</div><strong>{{ pendingDeleteRecords.total || 0 }}</strong><span>查看待删除队列 <el-icon><ArrowRight /></el-icon></span></div>
          <div class="metric-panel accent-green"><div class="metric-label">当前版本</div><strong>{{ dashboard.reconcile?.modified || 0 }}</strong><span>本次扫描发现变更</span></div>
        </div>
        <div class="dashboard-grid">
          <section class="content-panel category-panel"><div class="panel-heading"><div><h2>文档分类</h2><p>按文件名识别的原始知识分布</p></div><el-button text @click="switchView('library')">查看文件库 <el-icon><ArrowRight /></el-icon></el-button></div><div class="category-body"><div class="pie-chart" :style="{ background: categoryGradient }"><div class="pie-hole"><strong>{{ categoryTotal }}</strong><span>篇文档</span></div></div><div class="legend-list"><div v-for="(item, index) in categories" :key="item.name" class="legend-row"><i :class="`legend-dot dot-${index % 7}`"></i><span>{{ item.name }}</span><b>{{ item.value }}</b></div><div v-if="!categories.length" class="empty-copy">还没有文档分类数据</div></div></div></section>
          <section class="content-panel status-panel"><div class="panel-heading"><div><h2>维护状态</h2><p>当前声明的可用性分布</p></div></div><div class="status-list"><div class="status-row"><span><i class="status-dot green"></i>已核验</span><strong>{{ dashboard.verified_claims || 0 }}</strong><div class="status-track"><i :style="{ width: `${dashboard.claims_total ? dashboard.verified_claims / dashboard.claims_total * 100 : 0}%` }"></i></div></div><div class="status-row"><span><i class="status-dot amber"></i>未核验</span><strong>{{ dashboard.unverified_claims || 0 }}</strong><div class="status-track"><i class="amber-fill" :style="{ width: `${dashboard.claims_total ? dashboard.unverified_claims / dashboard.claims_total * 100 : 0}%` }"></i></div></div><div class="status-row"><span><i class="status-dot red"></i>存在争议</span><strong>{{ dashboard.contested_claims || 0 }}</strong><div class="status-track"><i class="red-fill" :style="{ width: `${dashboard.claims_total ? dashboard.contested_claims / dashboard.claims_total * 100 : 0}%` }"></i></div></div></div><div class="status-note"><el-icon><InfoFilled /></el-icon><span>未核验和存在争议的声明不会静默进入最终结论。</span></div></section>
        </div>
        <section class="content-panel activity-panel"><div class="panel-heading"><div><h2>本次扫描</h2><p>文件系统与维护台账的最新同步结果</p></div><el-tag :type="dashboard.scan?.running ? 'warning' : dashboard.scan?.status === 'failed' ? 'danger' : 'success'" effect="plain">{{ dashboard.scan?.running ? '进行中' : dashboard.scan?.status === 'completed' ? '已完成' : dashboard.scan?.status === 'interrupted' ? '已中断' : '已连接' }}</el-tag></div><div v-if="dashboard.scan?.total" class="scan-progress"><div class="scan-progress-meta"><span>{{ dashboard.scan.run_type === 'incremental_scan' ? '增量维护进度' : dashboard.scan.run_type === 'document_scan' ? '单篇维护进度' : dashboard.scan.run_type === 'batch_scan' ? '批量维护进度' : '全量维护进度' }}</span><b>{{ dashboard.scan.completed || 0 }} / {{ dashboard.scan.total }} 篇</b></div><el-progress :percentage="dashboard.scan.percent || 0" :status="dashboard.scan.status === 'failed' ? 'exception' : dashboard.scan.running ? undefined : 'success'" /><small>成功 {{ dashboard.scan.succeeded || 0 }} · 失败 {{ dashboard.scan.failed || 0 }}<span v-if="dashboard.scan.error"> · {{ dashboard.scan.error }}</span></small></div><div class="scan-grid"><div><span>新增</span><strong>{{ dashboard.reconcile?.added || 0 }}</strong></div><div><span>修改</span><strong>{{ dashboard.reconcile?.modified || 0 }}</strong></div><div><span>未变化</span><strong>{{ dashboard.reconcile?.unchanged || 0 }}</strong></div><div><span>缺失</span><strong>{{ dashboard.reconcile?.missing || 0 }}</strong></div></div></section>
      </section>

      <section v-else-if="activeView === 'docflow'" class="view-content docflow-view">
        <UploadTasks />
        <section class="docflow-upload">
          <div class="docflow-upload-head"><div><h2>导入文件</h2><p>可一次选择多份文件。上传新版时，请选择一份文件并指定原文档。</p></div><el-tag effect="plain" type="info">单个文件最大 20 MB</el-tag></div>
          <div class="docflow-controls">
            <label class="docflow-file-picker"><el-icon><UploadFilled /></el-icon><span>{{ docflowFile?.name || (docflowFiles.length ? `已选择 ${docflowFiles.length} 份文件` : '选择文件（可多选）') }}</span><input type="file" aria-label="选择上传文件" :multiple="!docflowVersionTarget" :disabled="docflowRunning" accept=".png,.jpg,.jpeg,.webp,.bmp,.pdf,.doc,.docx,.xlsx,.pptx,.txt,.md,.html" @change="selectDocflowFile"></label>
            <el-select v-model="docflowTarget" aria-label="上传入口" class="docflow-target" :disabled="docflowRunning" @change="changeUploadRoute"><el-option label="自动识别" value="auto" /><el-option label="媒体资料" value="media" /><el-option label="知识库资料" value="knowledge_base" /><el-option label="媒体 + 知识库" value="both" /></el-select>
            <el-select v-model="docflowVersionTarget" aria-label="文档版本" class="docflow-version-target" :disabled="docflowRunning || docflowTarget === 'both' || docflowFiles.length > 1" filterable placeholder="新建文档"><el-option label="新建逻辑文档" value="" /><el-option v-for="item in docflowVersionOptions" :key="item.document_id" :label="`${item.filename} · v${item.version_number} · ${item.document_id.slice(0, 12)}`" :value="item.document_id" /></el-select>
            <el-input v-model="docflowMediaId" aria-label="媒体 ID" placeholder="媒体 ID（可选）" class="docflow-media-id" :disabled="docflowRunning || docflowFiles.length > 1" />
            <el-button type="primary" :loading="docflowRunning" :disabled="!docflowFiles.length" @click="submitDocflow"><el-icon><Finished /></el-icon>{{ docflowFiles.length > 1 ? `处理 ${docflowFiles.length} 份文件` : '处理文件' }}</el-button>
          </div>
          <ul v-if="docflowFiles.length > 1" class="docflow-batch-list" aria-label="批量处理结果" aria-live="polite">
            <li v-for="(file, index) in docflowFiles" :key="index">
              <span class="docflow-batch-name">{{ file.name }}</span>
              <el-progress class="docflow-batch-progress" :percentage="docflowBatch[index]?.progress || 0" :show-text="false" />
              <el-tag size="small" :type="docflowBatch[index]?.type || 'info'" effect="plain">{{ docflowBatch[index]?.message || '待提交' }}</el-tag>
              <el-button v-if="docflowBatch[index]?.result" text type="primary" size="small" @click="docflowResult = docflowBatch[index].result">查看结果</el-button>
            </li>
          </ul>
          <div v-if="docflowRunning" class="docflow-live-progress" aria-live="polite">
            <div class="docflow-live-progress-head"><strong>{{ docflowProgress.label || '正在处理文件' }}</strong><span>{{ docflowProgress.percent || 0 }}%</span></div>
            <el-progress :percentage="docflowProgress.percent || 0" :show-text="false" />
            <div class="docflow-stage-list"><span :class="{ active: docflowProgress.percent >= 5 }">导入</span><span :class="{ active: docflowProgress.percent >= 20 }">提取</span><span :class="{ active: docflowProgress.percent >= 35 }">路由</span><span :class="{ active: docflowProgress.percent >= 48 }">写入 TOS</span><span :class="{ active: docflowProgress.percent >= 62 }">联网搜索</span><span :class="{ active: docflowProgress.percent >= 88 }">生成交付包</span></div>
          </div>
          <div v-if="docflowPreviewUrl" class="docflow-input-preview"><img :src="docflowPreviewUrl" :alt="docflowFile?.name || '上传文件预览'"><span>{{ docflowFile?.name }}</span></div>
        </section>

        <template v-if="docflowResult">
          <MediaHealthNotice v-if="docflowResult.route.targets.includes('media')" :key="docflowResult.version_id" :result="docflowResult" @review="switchView('reviews'); loadReviews()" @packages="openMediaPackages" />
          <el-alert v-if="docflowResult.reused_existing_version" :title="`内容重复，已复用 v${docflowResult.version_number}，没有新增版本`" :description="docflowResult.is_current === false ? '匹配到历史版本；最新版本和已发布版本均未改变。如需恢复历史内容，请明确执行恢复操作。' : '原健康结论与发布记录保持不变，没有重复解析或上传云端。'" type="success" show-icon :closable="false" />
          <section class="docflow-result-head">
            <div><div class="docflow-kicker">处理结果</div><h2>{{ docflowResult.filename }}</h2><p>文档 ID <code>{{ docflowResult.document_id }}</code><span v-if="docflowResult.version_id"> · 版本 ID <code>{{ docflowResult.version_id }}</code></span></p></div>
            <div class="toolbar-actions"><el-button plain @click="showDocflowVersions(docflowResult)">版本历史</el-button><el-button v-if="docflowResult.archive_url" type="primary" @click="downloadDocflowArchive"><el-icon><Download /></el-icon>下载媒体包</el-button></div>
          </section>
          <section class="docflow-summary">
            <div class="docflow-summary-row"><span>路由目标</span><div><el-tag v-for="target in docflowResult.route.targets" :key="target" effect="plain" type="success">{{ routeLabel(target) }}</el-tag><el-tag v-if="!docflowResult.route.targets.length" effect="plain" type="warning">待确认</el-tag></div></div>
            <div class="docflow-summary-row"><span>路由依据</span><p>{{ docflowResult.route.reason.join('；') }}</p></div>
            <div class="docflow-summary-row"><span>粗提取</span><div class="docflow-summary-detail"><el-tag :type="processStatusType(docflowResult.processing.extraction.status)" effect="plain">{{ processStatusLabel(docflowResult.processing.extraction.status) }}</el-tag><p v-if="docflowResult.processing.extraction.error">{{ docflowResult.processing.extraction.error }}</p></div></div>
            <div class="docflow-summary-row"><span>联网补充</span><div class="docflow-summary-detail"><el-tag :type="processStatusType(docflowResult.processing?.web_research?.status || 'not_applicable')" effect="plain">{{ webResearchStatusLabel(docflowResult.processing?.web_research?.status || 'not_applicable') }}</el-tag><p v-if="['failed', 'llm_failed', 'llm_unavailable'].includes(docflowResult.processing?.web_research?.status)">{{ docflowResult.processing?.web_research?.reason }}</p></div></div>
            <div class="docflow-summary-row"><span>TOS 原件</span><div class="docflow-summary-detail"><el-tag :type="processStatusType(docflowResult.processing?.tos_upload?.status || 'not_applicable')" effect="plain">{{ processStatusLabel(docflowResult.processing?.tos_upload?.status || 'not_applicable') }}</el-tag><p v-if="docflowResult.processing?.tos_upload?.reason">{{ docflowResult.processing.tos_upload.reason }}</p></div></div>
            <div v-if="docflowResult.media_id" class="docflow-summary-row"><span>媒体记录</span><div><code>{{ docflowResult.media_id }}</code><p>{{ docflowResult.media_name || '媒体名称尚未识别' }} · {{ docflowResult.media_created ? '已新建' : '已匹配' }}</p></div></div>
          </section>
          <section class="docflow-section">
            <div class="docflow-section-heading"><div><h3>粗提取字段</h3><p>只显示原件支持且通过引句核对的字段</p></div></div>
            <el-table :data="docflowResult.extracted_fields" empty-text="没有可核验的非空字段">
              <el-table-column label="范围" min-width="160"><template #default="{ row }">{{ row.placement_name || '媒体级' }}</template></el-table-column>
              <el-table-column prop="field" label="字段" width="180" />
              <el-table-column prop="value" label="内容" min-width="220" />
              <el-table-column prop="evidence" label="原件证据" min-width="300" />
            </el-table>
          </section>
          <section v-if="docflowResult.media_id" class="docflow-section">
            <div class="docflow-section-heading"><div><h3>媒体服务补充 JSON</h3><p>字段按媒体点位说明表返回；前端只显示有内容的字段</p></div><span v-if="docflowResult.archive_path" class="muted">{{ docflowResult.archive_path }}</span></div>
            <pre class="docflow-json">{{ JSON.stringify(docflowResult.supplement_json, null, 2) }}</pre>
          </section>
        </template>
      </section>


      <ClaimManager v-else-if="activeView === 'facts'" ref="claimManager" @changed="refreshAll" />
      <FileLibrary v-else-if="activeView === 'library'" ref="fileLibrary" @edit="editDocflowRecord" @new-version="startLibraryUpload" @scan="scanDocument" @changed="refreshAll" @import="startLibraryUpload()" />

      <section v-else-if="activeView === 'reviews'" class="view-content review-view">
        <div class="toolbar">
          <div class="filter-group"><el-input v-model="reviewSearch" clearable placeholder="搜索文章或待审内容"><template #prefix><el-icon><Search /></el-icon></template></el-input><el-button type="primary" plain @click="loadReviews"><el-icon><Search /></el-icon>搜索</el-button></div>
          <div class="queue-summary"><span>待处理</span><strong>{{ pendingCount }}</strong></div>
        </div>
        <section class="content-panel article-review-panel">
          <div class="panel-heading"><div><h2>冲突案例</h2><p>同一组文章的待审声明合并展示；先核对冲突字段，再按需打开原文。</p></div><el-tag type="warning" effect="plain">{{ groupedReviews.length }} 个案例</el-tag></div>
          <div class="article-review-list">
            <details v-for="group in groupedReviews" :key="group.document_id" class="article-review-group">
              <summary class="article-review-summary">
                <div class="article-review-title"><b>{{ reviewDocumentLabel(group.items[0], 'new') }} 与 {{ reviewDocumentLabel(group.items[0], 'old') }}</b></div>
                <div class="article-review-meta"><el-tag type="danger" effect="plain" size="small">{{ group.items.length }} 个冲突字段</el-tag><span>{{ group.items[0]?.created_at }}</span></div>
              </summary>
              <div class="article-review-items">
                <article v-for="item in group.items" :key="reviewItemKey(item)" class="review-case-item">
                  <div class="review-case-heading"><el-tag :type="item.proposed_relation === 'contradicts' ? 'danger' : 'warning'" size="small">{{ item.proposed_relation === 'contradicts' ? '冲突' : item.proposed_relation === 'duplicate' ? '重复' : '需判断' }}</el-tag><span>{{ item.new_predicate || item.new_subject || '待审字段' }}</span></div>
                  <ReviewDiffPair :new-label="reviewDocumentLabel(item, 'new')" :old-label="reviewDocumentLabel(item, 'old')" :new-text="reviewQuote(item, 'new') || item.new_object" :old-text="reviewQuote(item, 'old') || item.old_object" />
                  <p class="review-case-reason">{{ item.reason || '模型判断为冲突，但缺少足够信息确定哪一方正确。' }}</p>
                  <div class="review-item-foot"><span>{{ item.new_published_at || item.new_market || '' }} <template v-if="item.new_published_at && item.new_market"> · </template>{{ item.new_market || '' }}</span><el-button text type="primary" @click="openReview(item)">查看详情 <el-icon><ArrowRight /></el-icon></el-button></div>
                </article>
              </div>
            </details>
            <el-empty v-if="!groupedReviews.length" description="当前没有待处理的冲突案例" />
          </div>
        </section>
      </section>

      <TosStorage v-else-if="activeView === 'tos'" ref="tosStorage" />

      <section v-else-if="activeView === 'knowledgeSync'" class="view-content knowledge-sync-view">
        <KnowledgeCloud ref="knowledgeCloud" />
        <SmallBucketImport ref="smallBucketImport" @changed="refreshAll" />
        <el-alert v-if="knowledgeSync.latest_run && !knowledgeSync.latest_run.summary?.eligible" title="最近发布任务没有符合条件的本地文档（0 篇）；任务完成不代表发生了同步，也不代表知识库已连通。云端连接以本页上方实时检查为准。" type="info" :closable="false" show-icon />
        <div class="integrity-page-heading"><div><h2>火山方舟知识库同步</h2><p>仅同步通过维护门禁的知识库当前版本。</p></div><el-button type="primary" :loading="kbSyncRunning" @click="runKnowledgeSync"><el-icon><Refresh /></el-icon>立即同步</el-button></div>
        <section class="content-panel sync-run-summary"><div><small>最近任务</small><strong><el-tag v-if="knowledgeSync.latest_run" :type="syncStatusType(knowledgeSync.latest_run.status)" effect="plain">{{ syncStatusLabel(knowledgeSync.latest_run.status) }}</el-tag><span v-else>尚无记录</span></strong></div><div><small>开始时间</small><strong>{{ knowledgeSync.latest_run?.started_at || '—' }}</strong></div><div><small>结果</small><strong>{{ JSON.stringify(knowledgeSync.latest_run?.summary || {}) }}</strong></div><p v-if="knowledgeSync.latest_run?.error">{{ knowledgeSync.latest_run.error }}</p></section>
        <KnowledgeSyncRecords v-loading="knowledgeSyncLoading" :items="knowledgeSync.objects" @manage="switchView('library')" />
      </section>

      <section v-else-if="activeView === 'deletions'" class="view-content">
        <section class="content-panel pending-delete-panel">
          <div class="panel-heading"><div><h2>待删除文件</h2><p>待删除保留 3 天；立即删除后从页面隐藏，TOS 原件再保留 15 天供手动恢复</p></div><el-tag type="warning" effect="plain">{{ pendingDeleteRecords.total }} 条</el-tag></div>
          <el-table :data="pendingDeleteRecords.items" row-key="job_id" empty-text="当前没有待删除文件">
            <el-table-column label="文件" min-width="280"><template #default="{ row }"><div class="doc-cell"><div class="file-icon"><el-icon><Document /></el-icon></div><div><b>{{ row.filename }}</b><small>{{ row.document_id }} · v{{ row.version_number || '?' }} · {{ row.created_at }}</small></div></div></template></el-table-column>
            <el-table-column label="判定原因" min-width="260"><template #default="{ row }">{{ row.record_state_reason || row.reason || row.delete_reason || '重复或冲突文件，已由健康检测安排清理' }}</template></el-table-column>
            <el-table-column label="计划删除时间" min-width="190"><template #default="{ row }">{{ row.delete_after || row.delete_after_at || '待安排' }}</template></el-table-column>
            <el-table-column label="服务类型" width="180"><template #default="{ row }"><div class="tag-stack"><el-tag v-for="target in row.route_targets" :key="target" effect="plain">{{ routeLabel(target) }}</el-tag></div></template></el-table-column>
            <el-table-column label="操作" width="150"><template #default="{ row }"><el-button type="danger" plain @click="softDeletePendingRecord(row)">删除并隐藏</el-button></template></el-table-column>
          </el-table>
        </section>
      </section>
    </main>

    <el-dialog v-model="documentDialog" :title="documentDialogTitle" width="720px" destroy-on-close><el-form ref="documentFormRef" label-position="top"><el-form-item label="相对路径" required><el-input v-model="documentForm.relative_path" :disabled="Boolean(documentForm.doc_id)" placeholder="例如：行业新闻_文章标题.md（不写扩展名会自动补 .md）" /></el-form-item><el-form-item label="正文" required><el-input v-model="documentForm.content" type="textarea" :rows="16" placeholder="粘贴或输入 Markdown 原文" /></el-form-item></el-form><template #footer><el-button @click="documentDialog = false">取消</el-button><el-button type="primary" @click="saveDocument">保存文档</el-button></template></el-dialog>
    <el-dialog v-model="versionDialog" :title="`${versionDocument?.name || ''} · 版本历史`" width="680px"><el-table :data="versionRows" empty-text="没有版本记录"><el-table-column prop="version" label="版本" width="120"><template #default="{ row }"><el-tag :type="row.version === versionDocument?.version ? 'success' : 'info'">v{{ row.version }}{{ row.version === versionDocument?.version ? ' 当前' : '' }}</el-tag></template></el-table-column><el-table-column prop="created_at" label="创建时间" min-width="220" /><el-table-column label="操作" width="140"><template #default="{ row }"><el-button text type="primary" :disabled="row.version === versionDocument?.version" @click="rollbackVersion(row)">回滚</el-button></template></el-table-column></el-table></el-dialog>
    <el-dialog v-model="docflowVersionDialog" :title="`${docflowVersionDocument?.filename || ''} · 版本历史`" width="680px"><el-table :data="docflowVersionRows" row-key="version_id" empty-text="没有版本记录"><el-table-column label="版本" width="120"><template #default="{ row }"><el-tag :type="row.is_current ? 'success' : 'info'">v{{ row.version_number }}{{ row.is_current ? ' 当前' : '' }}</el-tag></template></el-table-column><el-table-column prop="created_at" label="创建时间" min-width="220" /><el-table-column label="操作" width="220"><template #default="{ row }"><el-button v-if="row.archive_url" text type="primary" tag="a" :href="apiUrl(row.archive_url)">下载包</el-button><el-button text type="primary" :disabled="row.is_current" @click="rollbackDocflowVersion(row)">回滚</el-button></template></el-table-column></el-table></el-dialog>
    <el-dialog v-model="docflowEditDialog" :title="`${docflowEditRecord?.filename || ''} · ${docflowEditKind === 'processed_markdown' ? '处理后 Markdown' : '在线编辑'}`" width="860px" destroy-on-close><el-input v-model="docflowEditContent" type="textarea" :rows="22" resize="vertical" spellcheck="false" /><template #footer><el-button @click="docflowEditDialog = false">取消</el-button><el-button type="primary" :loading="docflowEditSaving" @click="saveDocflowEdit">保存为新版本</el-button></template></el-dialog>
    <el-drawer v-model="reviewDrawer" class="review-drawer" title="冲突案例详情" size="720px">
      <template v-if="selectedReview">
        <el-alert v-if="selectedReview.task_type !== 'docflow_health' && scanBusy" title="知识库正在扫描，完成后可提交审批" type="warning" show-icon :closable="false" />
        <div class="drawer-kicker">{{ selectedReview.case_type === 'conflict' || selectedReview.proposed_relation === 'contradicts' ? '冲突待裁定' : selectedReview.proposed_relation === 'duplicate' ? '疑似重复' : '待人工判断' }} · 置信度 {{ reviewConfidencePercent(selectedReview.confidence) }}%</div>
        <h2 class="review-drawer-title">{{ reviewDocumentLabel(selectedReview, 'new') }} 与 {{ reviewDocumentLabel(selectedReview, 'old') }}</h2>
        <div class="drawer-section"><label>检查理由</label><p class="reason-copy">{{ selectedReview.reason || '检测到差异，需要核对原文。' }}</p></div>
        <div class="drawer-section">
          <label>冲突字段对比</label>
          <ReviewDiffPair :new-label="reviewDocumentLabel(selectedReview, 'new')" :old-label="reviewDocumentLabel(selectedReview, 'old')" :new-text="reviewQuote(selectedReview, 'new') || selectedReview.new_object" :old-text="reviewQuote(selectedReview, 'old') || selectedReview.old_object" />
          <p class="review-detail-context">{{ selectedReview.new_subject || selectedReview.old_subject }} · {{ selectedReview.new_predicate || selectedReview.old_predicate }} · {{ selectedReview.new_market || selectedReview.old_market || '未标注范围' }}</p>
        </div>
        <div class="drawer-section">
          <el-button plain @click="reviewOriginalsOpen = !reviewOriginalsOpen"><el-icon><Document /></el-icon>{{ reviewOriginalsOpen ? '收起原文' : '打开查看原文并处理' }}</el-button>
          <el-button v-if="reviewDocId(selectedReview, 'old') && !(selectedReview.task_type === 'docflow_health' && reviewDocId(selectedReview, 'new') === reviewDocId(selectedReview, 'old'))" plain :disabled="reviewSubmitting || (selectedReview.task_type !== 'docflow_health' && scanBusy)" @click="decideReview(selectedReview, 'keep_both')">两份都保留 / 不采纳冲突</el-button>
          <div v-if="reviewOriginalsOpen" class="review-original-grid">
            <section>
              <label>{{ reviewDocumentLabel(selectedReview, 'new') }}</label>
              <div class="source-content"><template v-for="(part, index) in quoteSegments(reviewContent(selectedReview, 'new'), reviewQuote(selectedReview, 'new'))" :key="`new-${index}`"><mark v-if="part.highlighted">{{ part.text }}</mark><template v-else>{{ part.text }}</template></template></div>
              <el-button type="primary" :disabled="reviewSubmitting || (selectedReview.task_type !== 'docflow_health' && scanBusy)" :aria-label="'保留 ' + reviewDocumentLabel(selectedReview, 'new')" @click="decideReview(selectedReview, 'keep_new')">保留此版本</el-button>
            </section>
            <section>
              <label>{{ reviewDocumentLabel(selectedReview, 'old') }}</label>
              <div class="source-content"><template v-for="(part, index) in quoteSegments(reviewContent(selectedReview, 'old'), reviewQuote(selectedReview, 'old'))" :key="`old-${index}`"><mark v-if="part.highlighted">{{ part.text }}</mark><template v-else>{{ part.text }}</template></template></div>
              <el-button type="primary" :disabled="reviewSubmitting || (selectedReview.task_type !== 'docflow_health' && scanBusy)" :aria-label="'保留 ' + reviewDocumentLabel(selectedReview, 'old')" @click="decideReview(selectedReview, 'keep_existing')">保留此版本</el-button>
            </section>
          </div>
        </div>
      </template>
    </el-drawer>
    <KnowledgeIdentityDialog ref="knowledgeIdentity" />
    <el-dialog v-model="scanProgressVisible" title="维护扫描进度" width="520px" :close-on-click-modal="true" :close-on-press-escape="true" :show-close="true">
      <div class="scan-dialog-copy">{{ dashboard.scan?.phase_label || (dashboard.scan?.running ? '正在准备扫描' : '扫描已结束') }}</div>
      <el-progress :percentage="dashboard.scan?.percent || 0" :status="dashboard.scan?.status === 'failed' ? 'exception' : dashboard.scan?.running ? undefined : 'success'" :stroke-width="12" />
      <div class="scan-dialog-meta"><span>{{ dashboard.scan?.completed || 0 }} / {{ dashboard.scan?.total || 0 }} 篇</span><span>成功 {{ dashboard.scan?.succeeded || 0 }} · 失败 {{ dashboard.scan?.failed || 0 }}</span></div>
      <el-alert v-if="dashboard.scan?.error" :title="dashboard.scan.error" type="error" show-icon :closable="false" />
      <template #footer><el-button @click="scanProgressVisible = false">关闭</el-button></template>
    </el-dialog>
  </div>
</template>
