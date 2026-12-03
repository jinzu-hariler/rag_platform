<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import TosStorage from './components/TosStorage.vue'
import KnowledgeCloud from './components/KnowledgeCloud.vue'

const tosStorage = ref(null)
const knowledgeCloud = ref(null)

const activeView = ref('docflow')
const loading = ref(false)
const error = ref('')
const dashboard = ref({ categories: [], labels: [] })
const documents = ref({ items: [], total: 0 })
const claims = ref({ items: [], total: 0 })
const reviews = ref({ items: [], total: 0 })
const categories = computed(() => dashboard.value.categories || [])

const documentFilters = reactive({ search: '', lifecycle: '', label: '', category: '', page: 1, page_size: 100 })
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
const reviewOriginalsOpen = ref(false)
const processRunning = ref(false)
const scanningDocumentId = ref('')
const selectedDocuments = ref([])
const scanProgressVisible = ref(false)
const scanPollBusy = ref(false)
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
const unifiedRecordSearch = ref('')
const docflowRecordFilters = reactive({ search: '', route_target: '', status: '', processing_status: '', created_from: '', created_to: '' })
const docflowRecordDateRange = ref([])
const selectedDocflowJobs = ref([])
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
const kbSyncRunning = ref(false)
const knowledgeSyncByVersion = computed(() => new Map(
  (knowledgeSync.value.objects || []).map((item) => [`${item.document_id}:${item.version_id}`, item]),
))
function knowledgeVersionSyncStatus(version) {
  return knowledgeSyncByVersion.value.get(`${version.document_id}:${version.version_id}`)?.status
    || version.knowledge_version?.knowledge_sync_status
    || (version.is_current && version.knowledge_document?.metadata?.knowledge_raw_tos_uri ? 'tos_only' : 'awaiting_extraction')
}
function knowledgeVersionRawStatus(version) {
  const metadata = version.is_current ? version.knowledge_document?.metadata : version.knowledge_version?.metadata
  return metadata?.knowledge_raw_tos_status || (metadata?.knowledge_raw_tos_uri ? 'uploaded' : null)
}
function recordStatusTags(version) {
  if (!version) return []
  if (version.record_source === 'knowledge_base') {
    const maintenance = version.knowledge_version?.maintenance_status || version.extraction_status
    const raw = knowledgeVersionRawStatus(version)
    const sync = knowledgeVersionSyncStatus(version)
    return [
      { label: `维护 ${processStatusLabel(maintenance)}`, type: maintenanceStatusType(maintenance) },
      ...(raw ? [{ label: `原件 ${processStatusLabel(raw)}`, type: processStatusType(raw) }] : []),
      { label: `知识库 ${syncStatusLabel(sync)}`, type: sync === 'succeeded' ? 'success' : syncStatusType(sync) },
      ...(version.is_current && version.knowledge_document?.metadata?.resolution_status === 'human_processed'
        ? [{ label: '已人工处理', type: 'success' }] : []),
    ]
  }
  return [
    { label: `粗提取 ${processStatusLabel(version.extraction_status)}`, type: processStatusType(version.extraction_status) },
    { label: `联网 ${webResearchStatusLabel(version.web_research_status)}`, type: processStatusType(version.web_research_status) },
    { label: `交付包 ${processStatusLabel(version.media_package_status || 'not_applicable')}`, type: processStatusType(version.media_package_status) },
  ]
}
function isProcessedMarkdownVersion(version) {
  const extension = String(version?.filename || '').split('.').pop().toLowerCase()
  return ['pdf', 'png', 'jpg', 'jpeg', 'webp', 'bmp'].includes(extension)
}
const groupedDocflowRecords = computed(() => {
  const groups = new Map()
  for (const item of docflowRecords.value.items || []) {
    const groupKey = `document:${item.document_id}`
    let group = groups.get(groupKey)
    if (!group) {
      group = {
        group_key: groupKey,
        media_id: item.media_id,
        media_name: item.media_name,
        document_id: item.document_id,
        route_targets: item.route_targets || [],
        versions: [],
      }
      groups.set(groupKey, group)
    }
    group.versions.push(item)
    if (!group.media_name && item.media_name) group.media_name = item.media_name
    for (const target of item.route_targets || []) {
      if (!group.route_targets.includes(target)) group.route_targets.push(target)
    }
  }
  return [...groups.values()].map((group) => {
    group.versions.sort((left, right) => (right.version_number || 0) - (left.version_number || 0))
    group.current = group.versions.find((item) => item.is_current) || group.versions[0]
    return group
  })
})
const unifiedArticleGroups = computed(() => {
  const groups = new Map()
  const normalizeName = (value) => String(value || '').trim().normalize('NFKC').toLocaleLowerCase()
  for (const document of documents.value.items || []) {
    const key = normalizeName(document.name || document.relative_path)
    groups.set(`article:${key}`, {
      group_key: `article:${key}`,
      title: document.name,
      knowledgeDocument: document,
      knowledgeVersions: document.versions || [],
      mediaGroups: [],
      sources: ['knowledge_base'],
    })
  }
  for (const mediaGroup of groupedDocflowRecords.value) {
    const filename = mediaGroup.current?.filename || mediaGroup.versions[0]?.filename || ''
    const key = normalizeName(filename)
    const articleKey = `article:${key}`
    let group = groups.get(articleKey)
    if (!group) {
      group = { group_key: articleKey, title: filename || mediaGroup.media_name || '未命名文章', knowledgeDocument: null, knowledgeVersions: [], mediaGroups: [], sources: [] }
      groups.set(articleKey, group)
    }
    group.mediaGroups.push(mediaGroup)
    if (!group.sources.includes('media')) group.sources.push('media')
  }
  return [...groups.values()].map((group) => {
    const knowledgeVersions = group.knowledgeVersions.map((version) => ({
      job_id: `kb:${group.knowledgeDocument.doc_id}:v${version.version}`,
      filename: `【知识库】${group.knowledgeDocument.name}`,
      document_id: group.knowledgeDocument.doc_id,
      version_id: version.version_id,
      version_number: version.version,
      created_at: version.created_at,
      is_current: version.is_current,
      extraction_status: version.maintenance_status || 'unscanned',
      web_research_status: 'not_applicable',
      tos_upload_status: 'not_applicable',
      record_source: 'knowledge_base',
      knowledge_document: group.knowledgeDocument,
      knowledge_version: version,
      route_targets: ['knowledge_base'],
    }))
    group.versions = [...group.mediaGroups.flatMap((mediaGroup) => mediaGroup.versions), ...knowledgeVersions]
      .sort((left, right) => (right.version_number || 0) - (left.version_number || 0))
    group.current = group.mediaGroups[0]?.current || knowledgeVersions.find((version) => version.is_current) || null
    group.knowledgeCurrent = knowledgeVersions.find((version) => version.is_current) || null
    group.mediaCurrent = group.mediaGroups.find((mediaGroup) => mediaGroup.current)?.current || null
    group.document_id = group.knowledgeDocument?.doc_id || group.mediaGroups[0]?.document_id || ''
    group.media_id = group.mediaGroups[0]?.media_id || null
    group.media_name = group.mediaGroups[0]?.media_name || null
    group.route_targets = [...new Set([
      ...(group.knowledgeDocument ? ['knowledge_base'] : []),
      ...group.mediaGroups.flatMap((mediaGroup) => mediaGroup.route_targets),
    ])]
    return group
  }).filter((group) => !docflowRecordFilters.route_target || group.route_targets.includes(docflowRecordFilters.route_target))
    .map((group) => {
      const target = docflowRecordFilters.route_target
      if (!target) return group
      const versions = group.versions.filter((version) =>
        target === 'knowledge_base' ? version.record_source === 'knowledge_base'
          : version.record_source !== 'knowledge_base' && (version.route_targets || []).includes('media'))
      return {
        ...group,
        versions,
        current: versions.find((version) => version.is_current) || versions[0] || null,
        knowledgeCurrent: target === 'knowledge_base' ? group.knowledgeCurrent : null,
        mediaCurrent: target === 'media' ? group.mediaCurrent : null,
        route_targets: [target],
      }
    }).filter((group) => group.versions.length)
    .sort((a, b) => a.title.localeCompare(b.title, 'zh-CN'))
})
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
  { key: 'claims', label: '录入记录', icon: 'DataAnalysis', hint: '知识库文章与媒体版本' },
  { key: 'reviews', label: '人工审批', icon: 'Warning', hint: '待处理队列' },
  { key: 'deletions', label: '待删除文件', icon: 'Delete', hint: '待删除与恢复保留' },
  { key: 'knowledgeSync', label: '知识库同步', icon: 'Upload', hint: '火山方舟同步状态' },
  { key: 'tos', label: '火山云存储', icon: 'Cloudy', hint: 'TOS 连接与文件增删改查' },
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
async function loadKnowledgeSync() { knowledgeSync.value = await api('/api/docflow/knowledge-sync') }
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
    if (wasScanRunning && !running) await Promise.all([loadDashboard(), loadDocuments(), loadClaims(), loadReviews(), loadKnowledgeSync()])
    wasScanRunning = running
  } catch (err) { error.value = err.message }
  finally { scanPollBusy.value = false }
}
async function refreshAll() {
  loading.value = true
  error.value = ''
  try { await Promise.all([loadDashboard(), loadDocuments(), loadClaims(), loadReviews(), loadDocflowRecords(), loadDocflowDocuments(), loadPendingDeleteRecords(), loadKnowledgeSync()]) }
  catch (err) { error.value = err.message }
  finally { loading.value = false }
}
function switchView(view) {
  activeView.value = view
}
async function refreshCurrentView() {
  loading.value = true
  error.value = ''
  try {
    if (activeView.value === 'docflow' || activeView.value === 'claims') {
      await Promise.all([loadDocflowRecords(), loadDocflowDocuments(), loadDocuments(), loadPendingDeleteRecords()])
    } else if (activeView.value === 'reviews') {
      await loadReviews()
    } else if (activeView.value === 'deletions') {
      await loadPendingDeleteRecords()
    } else if (activeView.value === 'knowledgeSync') {
      await loadKnowledgeSync()
    } else if (activeView.value === 'tos') {
      await tosStorage.value?.reload()
    } else {
      await Promise.all([loadDashboard(), loadDocuments(), loadClaims(), loadPendingDeleteRecords()])
    }
  } catch (err) { error.value = err.message }
  finally { loading.value = false }
}
function selectDocflowFile(event) {
  const file = event.target.files?.[0] || null
  docflowFile.value = file
  docflowResult.value = null
  const extension = String(file?.name || '').split('.').pop().toLowerCase()
  if (['md', 'txt', 'docx'].includes(extension)) docflowTarget.value = 'knowledge_base'
  else if (['pdf', 'png', 'jpg', 'jpeg', 'webp', 'bmp'].includes(extension)) docflowTarget.value = 'media'
  if (docflowPreviewUrl.value) URL.revokeObjectURL(docflowPreviewUrl.value)
  docflowPreviewUrl.value = file && file.type.startsWith('image/') ? URL.createObjectURL(file) : ''
}
async function submitDocflow() {
  if (!docflowFile.value) return ElMessage.warning('请先选择文件')
  docflowRunning.value = true
  docflowResult.value = null
  docflowProgress.value = { stage: 'queued', label: '已进入处理队列', percent: 1 }
  let versionTarget = docflowVersionTarget.value
  const buildForm = () => {
    const form = new FormData()
    form.append('file', docflowFile.value)
    form.append('target', docflowTarget.value)
    if (docflowMediaId.value.trim()) form.append('media_id', docflowMediaId.value.trim())
    if (versionTarget) form.append('version_of_document_id', versionTarget)
    return form
  }
  const upload = (form) => new Promise((resolve, reject) => {
    const request = new XMLHttpRequest()
    request.open('POST', '/api/docflow/jobs/async')
    request.responseType = 'json'
    request.upload.addEventListener('progress', (event) => {
      const percent = event.lengthComputable ? Math.round((event.loaded / event.total) * 12) : 5
      docflowProgress.value = { stage: 'uploading', label: '正在上传文件', percent: Math.max(2, percent) }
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
  try {
    let payload
    try {
      payload = await upload(buildForm())
    } catch (err) {
      const existingDocumentId = err.status === 409 ? err.payload?.document_id : null
      if (!existingDocumentId) throw err
      await ElMessageBox.confirm(
        `${err.message}\n\n确认后将以同一文档 ID 覆盖录入，并新增一个不可变版本。`,
        '该文件已入库，是否覆盖？',
        { type: 'warning', confirmButtonText: '覆盖并重录入', cancelButtonText: '取消' },
      )
      versionTarget = existingDocumentId
      docflowVersionTarget.value = existingDocumentId
      payload = await upload(buildForm())
    }
    let job = payload
    while (job.status === 'running') {
      await new Promise((resolve) => window.setTimeout(resolve, 700))
      job = await api(`/api/docflow/jobs/${encodeURIComponent(payload.job_id)}`)
      if (job.progress) docflowProgress.value = job.progress
    }
    if (job.status !== 'completed') throw new Error(job.error || '文件处理失败')
    docflowProgress.value = job.progress || { stage: 'completed', label: '处理完成', percent: 100 }
    docflowResult.value = normalizeDocflowResult(job.result)
    const waitsForScan = job.result?.scan?.mode === 'awaiting_manual_scan'
    const extractionSucceeded = job.result?.processing?.extraction?.status === 'succeeded'
    ElMessage.success(waitsForScan && extractionSucceeded ? '粗提取完成，等待手动扫描' : '文件处理完成')
    await Promise.all([
      loadDocflowRecords(), loadDocflowDocuments(), loadPendingDeleteRecords(),
      ...(waitsForScan ? [loadDocuments(), loadReviews(), loadKnowledgeSync()] : []),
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
function processStatusType(status) { return ['succeeded', 'succeeded_no_fields', 'uploaded'].includes(status) ? 'success' : ['failed', 'llm_failed'].includes(status) ? 'danger' : 'warning' }
function webResearchStatusLabel(status) {
  return ['succeeded', 'succeeded_no_fields', 'no_results', 'no_pages'].includes(status) ? '已搜索' : processStatusLabel(status)
}
function processStatusLabel(status) {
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
    running: '同步中', uploading: '上传中', registered: '已登记', succeeded: '已同步',
    tos_only: '仅存于 TOS', pending_delete: '待清理远端版本', deleted: '已从知识库删除',
    awaiting_extraction: '等待扫描', pending_extraction: '等待抽取',
    failed: '失败', partial: '部分成功', completed: '已完成', skipped: '已跳过',
  })[status] || status || '未知'
}
function syncStatusType(status) {
  return ({
    running: 'warning', uploading: 'warning', registered: 'success', succeeded: 'success',
    tos_only: 'warning', pending_delete: 'warning', deleted: 'info', failed: 'danger',
    partial: 'warning', completed: 'success', skipped: 'info',
  })[status] || 'info'
}
function knowledgeVersionLabel(versionId) {
  const match = String(versionId || '').match(/:v(\d+)$/)
  return match ? `v${match[1]}` : versionId || '—'
}
function applyDocflowRecordFilters() {
  docflowRecordFilters.created_from = docflowRecordDateRange.value?.[0] || ''
  docflowRecordFilters.created_to = docflowRecordDateRange.value?.[1] || ''
  docflowRecordPage.value = 1
  loadDocflowRecords()
}
async function applyUnifiedRecordFilters() {
  docflowRecordPage.value = 1
  docflowRecordFilters.search = unifiedRecordSearch.value.trim()
  documentFilters.search = unifiedRecordSearch.value.trim()
  await Promise.all([loadDocflowRecords(), loadDocuments()])
}
function handleDocflowJobSelection(rows) {
  selectedDocflowJobs.value = rows.flatMap((row) => (row.versions || []).filter((version) => version.record_source !== 'knowledge_base').map((version) => version.job_id)).filter(Boolean)
}
async function deleteDocflowJobs(rows) {
  const knowledgeDocument = (rows || []).find((row) => row.record_source === 'knowledge_base')?.knowledge_document
  if (knowledgeDocument) return deleteDocument(knowledgeDocument)
  const jobIds = (rows || []).map((row) => typeof row === 'string' ? row : row.job_id).filter(Boolean)
  if (!jobIds.length) return ElMessage.warning('请先选择录入记录')
  try {
    await ElMessageBox.confirm(`将 ${jobIds.length} 条录入记录移入待删除队列，保留 3 天。之后原件还会保留 15 天供手动恢复。`, '移入待删除队列', { type: 'warning', confirmButtonText: '移入队列', cancelButtonText: '取消' })
    const result = await api('/api/docflow/records', { method: 'DELETE', body: JSON.stringify({ job_ids: jobIds }) })
    selectedDocflowJobs.value = []
    await Promise.all([loadDocflowRecords(), loadDocflowDocuments(), loadPendingDeleteRecords()])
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
  if (docflowResult.value?.archive_url) window.location.assign(docflowResult.value.archive_url)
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
    await Promise.all([loadDocflowRecords(), loadDocflowDocuments(), loadPendingDeleteRecords()])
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
function reviewContent(item, side) { return item[`${side}_document_content`] || item[`${side}_content`] || '' }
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
  try {
    const keepNew = decision === 'keep_new'
    const keepTitle = reviewDocumentLabel(item, keepNew ? 'new' : 'old')
    await ElMessageBox.confirm(
      `保留“${keepTitle || '所选文章'}”并将另一方移入软删除。${reviewDocId(item, 'new') && reviewDocId(item, 'new') === reviewDocId(item, 'old') ? '两者属于同一逻辑文档，只会撤回败方版本参与维护，不会删除整篇文章。' : ''}`,
      '确认处理冲突案例',
      { type: 'warning', confirmButtonText: '确认保留', cancelButtonText: '返回' },
    )
    if (item.task_type === 'docflow_health') {
      const preferredDocumentId = reviewDocId(item, keepNew ? 'new' : 'old')
      if (!item.candidate_id || !preferredDocumentId) throw new Error('媒体审批任务缺少候选或文档标识')
      await api(`/api/docflow/health-tasks/${encodeURIComponent(item.candidate_id)}/decision`, {
        method: 'POST',
        body: JSON.stringify({ preferred_document_id: preferredDocumentId }),
      })
    } else {
      await api(`/api/reviews/${encodeURIComponent(item.case_id || item.task_id)}/decision`, {
        method: 'POST',
        body: JSON.stringify({ decision }),
      })
    }
    ElMessage.success(`已保留“${keepTitle || '所选文章'}”`)
    reviewDrawer.value = false
    await Promise.all([refreshAll(), loadReviews()])
  } catch (err) { if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message || '审批失败') }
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
function applyClaimFilters() { Object.assign(claimFilters, { search: claimDraft.search || '', lifecycle_status: claimDraft.lifecycle_status || '', verification_status: claimDraft.verification_status || '', category: claimDraft.category || '', page: 1 }); loadClaims() }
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
  }, 700)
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
      <header class="topbar"><div><div class="eyebrow">{{ activeView === 'docflow' ? 'DOCFLOW / ROUTING OPS' : 'SCREEN / KNOWLEDGE OPS' }}</div><h1>{{ viewMeta.label }}</h1><p>{{ viewMeta.hint }} · {{ new Date().toLocaleDateString('zh-CN') }} <el-tag v-if="dashboard.scan?.running" type="warning" size="small" effect="plain" class="scan-badge">后台{{ dashboard.scan.run_type === 'incremental_scan' ? '增量' : dashboard.scan.run_type === 'document_scan' ? '单篇' : dashboard.scan.run_type === 'batch_scan' ? '批量' : '全量' }}扫描中 {{ dashboard.scan.percent || 0 }}%</el-tag><el-tag v-else-if="dashboard.scan?.status === 'interrupted'" type="danger" size="small" effect="plain" class="scan-badge">上次扫描已中断</el-tag></p></div><div class="top-actions"><el-button v-if="dashboard.scan?.run_id" plain @click="openScanProgress"><el-icon><View /></el-icon>{{ dashboard.scan.running ? '查看扫描进度' : '最近扫描' }}</el-button><el-button circle text :loading="loading" @click="refreshCurrentView" title="刷新当前页面"><el-icon><Refresh /></el-icon></el-button><template v-if="activeView !== 'docflow' && activeView !== 'claims' && activeView !== 'deletions' && activeView !== 'tos'"><el-button plain :loading="processRunning" @click="runProcess(true)"><el-icon><Finished /></el-icon>全量扫描</el-button><el-button type="primary" :loading="processRunning" @click="runProcess(false)"><el-icon><VideoPlay /></el-icon>增量扫描</el-button></template></div></header>
      <el-alert v-if="error" :title="error" type="error" show-icon closable @close="error = ''" class="page-alert" />

      <section v-if="activeView === 'dashboard'" class="view-content dashboard-view">
        <div class="metric-grid">
          <div class="metric-panel accent-blue"><div class="metric-label">原始文档</div><strong>{{ dashboard.documents_total || 0 }}</strong><span>活跃 {{ dashboard.active_documents || 0 }} · 缺失 {{ dashboard.missing_documents || 0 }}</span></div>
          <div class="metric-panel accent-orange"><div class="metric-label">事实声明</div><strong>{{ dashboard.claims_total || 0 }}</strong><span>已核验 {{ dashboard.verified_claims || 0 }} · 争议 {{ dashboard.contested_claims || 0 }}</span></div>
          <div class="metric-panel accent-red clickable" @click="switchView('deletions')"><div class="metric-label">待删除文件</div><strong>{{ pendingDeleteRecords.total || 0 }}</strong><span>查看待删除队列 <el-icon><ArrowRight /></el-icon></span></div>
          <div class="metric-panel accent-green"><div class="metric-label">当前版本</div><strong>{{ dashboard.reconcile?.modified || 0 }}</strong><span>本次扫描发现变更</span></div>
        </div>
        <div class="dashboard-grid">
          <section class="content-panel category-panel"><div class="panel-heading"><div><h2>文档分类</h2><p>按文件名识别的原始知识分布</p></div><el-button text @click="switchView('claims')">查看录入记录 <el-icon><ArrowRight /></el-icon></el-button></div><div class="category-body"><div class="pie-chart" :style="{ background: categoryGradient }"><div class="pie-hole"><strong>{{ categoryTotal }}</strong><span>篇文档</span></div></div><div class="legend-list"><div v-for="(item, index) in categories" :key="item.name" class="legend-row"><i :class="`legend-dot dot-${index % 7}`"></i><span>{{ item.name }}</span><b>{{ item.value }}</b></div><div v-if="!categories.length" class="empty-copy">还没有文档分类数据</div></div></div></section>
          <section class="content-panel status-panel"><div class="panel-heading"><div><h2>维护状态</h2><p>当前声明的可用性分布</p></div></div><div class="status-list"><div class="status-row"><span><i class="status-dot green"></i>已核验</span><strong>{{ dashboard.verified_claims || 0 }}</strong><div class="status-track"><i :style="{ width: `${dashboard.claims_total ? dashboard.verified_claims / dashboard.claims_total * 100 : 0}%` }"></i></div></div><div class="status-row"><span><i class="status-dot amber"></i>未核验</span><strong>{{ dashboard.unverified_claims || 0 }}</strong><div class="status-track"><i class="amber-fill" :style="{ width: `${dashboard.claims_total ? dashboard.unverified_claims / dashboard.claims_total * 100 : 0}%` }"></i></div></div><div class="status-row"><span><i class="status-dot red"></i>存在争议</span><strong>{{ dashboard.contested_claims || 0 }}</strong><div class="status-track"><i class="red-fill" :style="{ width: `${dashboard.claims_total ? dashboard.contested_claims / dashboard.claims_total * 100 : 0}%` }"></i></div></div></div><div class="status-note"><el-icon><InfoFilled /></el-icon><span>未核验和存在争议的声明不会静默进入最终结论。</span></div></section>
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

      <section v-if="false && activeView === 'documents'" class="view-content">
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
            <el-table-column type="expand" width="42"><template #default="{ row }"><div class="document-version-list"><el-table :data="row.versions || []" row-key="version_id" size="small" empty-text="没有版本记录"><el-table-column label="版本" width="150"><template #default="{ row: version }"><div class="version-state-cell"><el-tag :type="version.is_current ? 'success' : 'info'" size="small" effect="plain">v{{ version.version }}{{ version.is_current ? ' 当前' : '' }}</el-tag><small>{{ version.created_at }}</small></div></template></el-table-column><el-table-column label="维护状态" min-width="220"><template #default="{ row: version }"><div class="tag-stack"><el-tag :type="maintenanceStatusType(version.maintenance_status)" size="small" effect="plain">{{ version.maintenance_status_display }}</el-tag><el-tag v-for="label in version.maintenance_labels || []" :key="label" :type="labelType(label)" size="small" effect="light">{{ label }}</el-tag><el-tooltip v-if="version.maintenance_error" :content="version.maintenance_error" placement="top"><el-tag type="danger" size="small">查看失败原因</el-tag></el-tooltip></div></template></el-table-column><el-table-column label="扫描记录" min-width="240"><template #default="{ row: version }"><span class="version-maintenance-note">{{ version.maintenance_scanned_at ? `最近扫描 ${version.maintenance_scanned_at}` : '该版本尚未完成维护扫描' }}</span></template></el-table-column></el-table></div></template></el-table-column>
            <el-table-column label="文档" min-width="350"><template #default="{ row }"><div class="doc-cell"><div class="file-icon"><el-icon><Document /></el-icon></div><div><b>{{ row.name }}</b><small>{{ row.relative_path }} · v{{ row.version }}</small></div></div></template></el-table-column>
            <el-table-column label="分类" width="150"><template #default="{ row }"><el-tag effect="plain" size="small">{{ row.category }}</el-tag></template></el-table-column>
            <el-table-column label="当前版本维护状态" min-width="210"><template #default="{ row }"><div class="tag-stack"><el-tag :type="maintenanceStatusType(currentDocumentVersion(row)?.maintenance_status || row.metadata.maintenance_status)" size="small" effect="plain">{{ currentDocumentVersion(row)?.maintenance_status_display || row.metadata.maintenance_status_display || '未扫描' }}</el-tag><el-tag v-if="resolutionStatusLabel(row.metadata.resolution_status)" :type="resolutionStatusType(row.metadata.resolution_status)" size="small" effect="light">{{ resolutionStatusLabel(row.metadata.resolution_status) }}</el-tag><el-tooltip v-if="currentDocumentVersion(row)?.maintenance_error || row.metadata.maintenance_error" :content="currentDocumentVersion(row)?.maintenance_error || row.metadata.maintenance_error" placement="top"><el-tag type="danger" size="small">查看失败原因</el-tag></el-tooltip></div></template></el-table-column>
            <el-table-column label="状态" width="100"><template #default="{ row }"><el-tag :type="statusType(row.lifecycle)" size="small">{{ displayStatus(row.lifecycle) }}</el-tag></template></el-table-column>
            <el-table-column label="大小" width="100"><template #default="{ row }">{{ formatBytes(row.size_bytes) }}</template></el-table-column>
            <el-table-column label="操作" width="340" fixed="right"><template #default="{ row }"><el-button text type="primary" :loading="scanningDocumentId === row.doc_id" :disabled="row.lifecycle !== 'active' || scanBusy" @click="scanDocument(row)">扫描</el-button><el-button text type="primary" :disabled="scanBusy" @click="showVersions(row)">版本</el-button><el-button text type="primary" :disabled="scanBusy" @click="editDocument(row)">编辑</el-button><el-button v-if="row.lifecycle === 'deleted'" text type="success" :disabled="scanBusy" @click="restoreDocument(row)">恢复</el-button><el-button v-else text type="danger" :disabled="scanBusy" @click="deleteDocument(row)">删除</el-button></template></el-table-column>
          </el-table>
          <div class="table-footer"><span>共 {{ documents.total }} 篇</span><el-pagination v-model:current-page="documentFilters.page" :page-size="documentFilters.page_size" :total="documents.total" layout="prev, pager, next" @current-change="loadDocuments" /></div>
        </div>
      </section>

      <section v-else-if="activeView === 'claims'" class="view-content">
        <div class="toolbar">
          <div class="filter-group">
            <el-input v-model="unifiedRecordSearch" clearable placeholder="搜索文章或媒体名称" @keyup.enter="applyUnifiedRecordFilters"><template #prefix><el-icon><Search /></el-icon></template></el-input>
            <el-select v-model="docflowRecordFilters.route_target" clearable placeholder="服务类型"><el-option label="媒体服务" value="media" /><el-option label="知识库" value="knowledge_base" /></el-select>
            <el-select v-model="docflowRecordFilters.processing_status" clearable placeholder="处理状态"><el-option label="提取成功" value="extraction_succeeded" /><el-option label="提取失败" value="extraction_failed" /><el-option label="联网失败" value="web_failed" /><el-option label="TOS 已上传" value="tos_uploaded" /><el-option label="TOS 失败" value="tos_failed" /></el-select>
            <el-select v-model="docflowRecordFilters.status" clearable placeholder="处理状态"><el-option label="正常" value="active" /><el-option label="已处理" value="processed" /></el-select>
            <el-date-picker v-model="docflowRecordDateRange" type="daterange" value-format="YYYY-MM-DD" range-separator="至" start-placeholder="开始日期" end-placeholder="结束日期" />
            <el-button type="primary" @click="applyUnifiedRecordFilters"><el-icon><Search /></el-icon>搜索</el-button>
          </div>
          <div class="toolbar-actions">
            <el-button plain @click="Promise.all([loadDocflowRecords(), loadDocuments()])"><el-icon><Refresh /></el-icon>刷新</el-button>
            <el-button type="danger" plain :disabled="!selectedDocflowJobs.length" @click="deleteDocflowJobs(selectedDocflowJobs)"><el-icon><Delete /></el-icon>批量删除{{ selectedDocflowJobs.length ? `（${selectedDocflowJobs.length}）` : '' }}</el-button>
          </div>
        </div>
        <p class="records-subtitle">知识库文章与媒体录入按文件名归并；展开文章查看两套服务各自的版本状态 · {{ docflowRecords.database || '读取中' }}</p>
        <div class="table-panel">
          <el-table :data="unifiedArticleGroups" row-key="group_key" empty-text="还没有知识库文章或媒体录入记录" @selection-change="handleDocflowJobSelection">
            <el-table-column type="selection" width="48" reserve-selection />
            <el-table-column type="expand"><template #default="{ row }"><div class="docflow-version-list"><el-table :data="row.versions" row-key="job_id" size="small" empty-text="没有版本记录"><el-table-column label="文件 / 版本" min-width="270"><template #default="{ row: version }"><div class="doc-cell"><div class="file-icon"><el-icon><Document /></el-icon></div><div><b>{{ version.filename }}</b><small>{{ version.document_id }} · v{{ version.version_number || '?' }}{{ version.is_current ? ' 当前' : '' }} · {{ version.created_at }}</small></div></div></template></el-table-column><el-table-column label="处理状态" min-width="240"><template #default="{ row: version }"><div class="tag-stack"><el-tag v-for="tag in recordStatusTags(version)" :key="tag.label" :type="tag.type" size="small" effect="plain">{{ tag.label }}</el-tag></div></template></el-table-column><el-table-column label="操作" width="420"><template #default="{ row: version }"><el-button v-if="version.record_source === 'knowledge_base' && version.is_current" text type="success" :loading="scanningDocumentId === version.knowledge_document?.doc_id" :disabled="scanBusy" @click="scanDocument(version.knowledge_document)">扫描</el-button><el-button text type="primary" @click="showDocflowVersions(version)">版本历史</el-button><el-button text type="primary" :loading="docflowEditLoading && docflowEditRecord?.job_id === version.job_id" @click="editDocflowRecord(version)">{{ isProcessedMarkdownVersion(version) ? '编辑处理后 Markdown' : '在线编辑' }}</el-button><el-button v-if="version.archive_url" text type="primary" tag="a" :href="version.archive_url">下载媒体包</el-button><el-button text type="danger" @click="deleteDocflowJobs([version])">删除</el-button></template></el-table-column></el-table></div><div class="docflow-record-details"><section><h3>当前版本粗提取字段</h3><div v-for="item in (row.current?.extraction_fields || [])" :key="`${item.field}-${item.value}-${item.placement_name || ''}`" class="docflow-record-fact"><b>{{ item.placement_name || '媒体级' }} · {{ item.field }}</b><span>{{ item.value }}</span><small>{{ item.evidence }}</small></div><p v-if="!row.current?.extraction_fields?.length" class="muted">没有非空粗提取字段</p></section><section v-if="row.current?.media_id"><h3>媒体服务 JSON</h3><pre class="docflow-json">{{ JSON.stringify(row.current.supplement_json, null, 2) }}</pre></section><section><h3>服务目标与标识</h3><div class="tag-stack"><el-tag v-for="target in row.route_targets" :key="target" effect="plain" :type="target === 'media' ? 'success' : 'info'">{{ routeLabel(target) }}</el-tag></div><p>逻辑文档 {{ row.document_id }} · {{ row.versions.length }} 个版本</p></section></div></template></el-table-column>
            <el-table-column label="文章" min-width="300"><template #default="{ row }"><div class="doc-cell"><div class="file-icon"><el-icon><Document /></el-icon></div><div><b>{{ row.title }}</b><small>{{ row.document_id }} · {{ row.versions.length }} 个版本</small></div></div></template></el-table-column>
            <el-table-column label="当前版本" min-width="170"><template #default="{ row }"><div class="tag-stack"><el-tag v-if="row.knowledgeCurrent" type="info" effect="plain">知识库 v{{ row.knowledgeCurrent.version_number }}</el-tag><el-tag v-if="row.mediaCurrent" type="success" effect="plain">媒体 v{{ row.mediaCurrent.version_number }}</el-tag></div></template></el-table-column>
            <el-table-column label="服务类型" width="180"><template #default="{ row }"><div class="tag-stack"><el-tag v-for="target in row.route_targets" :key="target" effect="plain" :type="target === 'media' ? 'success' : 'info'">{{ routeLabel(target) }}</el-tag></div></template></el-table-column>
            <el-table-column label="最新处理" min-width="290"><template #default="{ row }"><div class="tag-stack"><el-tag v-for="tag in recordStatusTags(row.current)" :key="tag.label" :type="tag.type" size="small" effect="plain">{{ tag.label }}</el-tag></div></template></el-table-column>
          </el-table>
          <div class="table-footer"><span>共 {{ unifiedArticleGroups.length }} 篇文章 · 知识库 {{ documents.total }} 篇 · 媒体 {{ docflowRecords.total }} 个版本</span></div>
        </div>
      </section>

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
                  <div class="review-case-diff"><div><small>{{ reviewDocumentLabel(item, 'new') }}</small><p>{{ reviewQuote(item, 'new') || `${item.new_subject || ''} ${item.new_predicate || ''} ${item.new_object || '暂无引文'}` }}</p></div><div><small>{{ reviewDocumentLabel(item, 'old') }}</small><p>{{ reviewQuote(item, 'old') || `${item.old_subject || ''} ${item.old_predicate || ''} ${item.old_object || '暂无引文'}` }}</p></div></div>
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
        <el-alert v-if="knowledgeSync.latest_run && !knowledgeSync.latest_run.summary?.eligible" title="最近发布任务没有符合条件的本地文档（0 篇）；任务完成不代表发生了同步，也不代表知识库已连通。云端连接以本页上方实时检查为准。" type="info" :closable="false" show-icon />
        <div class="integrity-page-heading"><div><h2>火山方舟知识库同步</h2><p>仅同步通过维护门禁的知识库当前版本。</p></div><el-button type="primary" :loading="kbSyncRunning" @click="runKnowledgeSync"><el-icon><Refresh /></el-icon>立即同步</el-button></div>
        <section class="content-panel sync-run-summary"><div><small>最近任务</small><strong><el-tag v-if="knowledgeSync.latest_run" :type="syncStatusType(knowledgeSync.latest_run.status)" effect="plain">{{ syncStatusLabel(knowledgeSync.latest_run.status) }}</el-tag><span v-else>尚无记录</span></strong></div><div><small>开始时间</small><strong>{{ knowledgeSync.latest_run?.started_at || '—' }}</strong></div><div><small>结果</small><strong>{{ JSON.stringify(knowledgeSync.latest_run?.summary || {}) }}</strong></div><p v-if="knowledgeSync.latest_run?.error">{{ knowledgeSync.latest_run.error }}</p></section>
        <section class="content-panel sync-object-list"><div class="panel-heading"><div><h2>文档同步状态</h2><p>按文章版本显示原件、知识库及远端清理状态</p></div><el-tag effect="plain">{{ knowledgeSync.objects.length }} 个版本</el-tag></div><el-table :data="knowledgeSync.objects" row-key="version_id" empty-text="还没有同步过的知识库文档"><el-table-column prop="filename" label="文件名" min-width="280" show-overflow-tooltip /><el-table-column prop="document_id" label="文档 ID" min-width="230" /><el-table-column label="版本" min-width="110"><template #default="{ row }">{{ knowledgeVersionLabel(row.version_id) }}</template></el-table-column><el-table-column label="状态" width="160"><template #default="{ row }"><el-tag :type="syncStatusType(row.status)" effect="plain">{{ syncStatusLabel(row.status) }}</el-tag></template></el-table-column><el-table-column prop="last_synced_at" label="最近同步" min-width="200" /><el-table-column prop="reason" label="说明" min-width="260" show-overflow-tooltip /></el-table></section>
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
    <el-dialog v-model="docflowVersionDialog" :title="`${docflowVersionDocument?.filename || ''} · 版本历史`" width="680px"><el-table :data="docflowVersionRows" row-key="version_id" empty-text="没有版本记录"><el-table-column label="版本" width="120"><template #default="{ row }"><el-tag :type="row.is_current ? 'success' : 'info'">v{{ row.version_number }}{{ row.is_current ? ' 当前' : '' }}</el-tag></template></el-table-column><el-table-column prop="created_at" label="创建时间" min-width="220" /><el-table-column label="操作" width="220"><template #default="{ row }"><el-button v-if="row.archive_url" text type="primary" tag="a" :href="row.archive_url">下载包</el-button><el-button text type="primary" :disabled="row.is_current" @click="rollbackDocflowVersion(row)">回滚</el-button></template></el-table-column></el-table></el-dialog>
    <el-dialog v-model="docflowEditDialog" :title="`${docflowEditRecord?.filename || ''} · ${docflowEditKind === 'processed_markdown' ? '处理后 Markdown' : '在线编辑'}`" width="860px" destroy-on-close><el-input v-model="docflowEditContent" type="textarea" :rows="22" resize="vertical" spellcheck="false" /><template #footer><el-button @click="docflowEditDialog = false">取消</el-button><el-button type="primary" :loading="docflowEditSaving" @click="saveDocflowEdit">保存为新版本</el-button></template></el-dialog>
    <el-drawer v-model="reviewDrawer" class="review-drawer" title="冲突案例详情" size="720px">
      <template v-if="selectedReview">
        <div class="drawer-kicker">{{ selectedReview.case_type === 'conflict' || selectedReview.proposed_relation === 'contradicts' ? '冲突待裁定' : selectedReview.proposed_relation === 'duplicate' ? '疑似重复' : '待人工判断' }} · 置信度 {{ reviewConfidencePercent(selectedReview.confidence) }}%</div>
        <h2 class="review-drawer-title">{{ reviewDocumentLabel(selectedReview, 'new') }} 与 {{ reviewDocumentLabel(selectedReview, 'old') }}</h2>
        <div class="drawer-section"><label>模型判断理由</label><p class="reason-copy">{{ selectedReview.reason || '模型判断存在冲突，但缺少足够信息确定哪一方正确。' }}</p></div>
        <div class="drawer-section">
          <label>冲突字段对比</label>
          <div class="review-detail-pair">
            <div><small>{{ reviewDocumentLabel(selectedReview, 'new') }} · {{ selectedReview.new_predicate || '字段' }}</small><p>{{ reviewQuote(selectedReview, 'new') || selectedReview.new_object || '暂无引文' }}</p></div>
            <div><small>{{ reviewDocumentLabel(selectedReview, 'old') }} · {{ selectedReview.old_predicate || '字段' }}</small><p>{{ reviewQuote(selectedReview, 'old') || selectedReview.old_object || '暂无引文' }}</p></div>
          </div>
          <p class="review-detail-context">{{ selectedReview.new_subject || selectedReview.old_subject }} · {{ selectedReview.new_predicate || selectedReview.old_predicate }} · {{ selectedReview.new_market || selectedReview.old_market || '未标注范围' }}</p>
        </div>
        <div class="drawer-section">
          <el-button plain @click="reviewOriginalsOpen = !reviewOriginalsOpen"><el-icon><Document /></el-icon>{{ reviewOriginalsOpen ? '收起原文' : '打开查看原文并处理' }}</el-button>
          <div v-if="reviewOriginalsOpen" class="review-original-grid">
            <section>
              <label>{{ reviewDocumentLabel(selectedReview, 'new') }}</label>
              <div class="source-content"><template v-for="(part, index) in quoteSegments(reviewContent(selectedReview, 'new'), reviewQuote(selectedReview, 'new'))" :key="`new-${index}`"><mark v-if="part.highlighted">{{ part.text }}</mark><template v-else>{{ part.text }}</template></template></div>
              <el-button type="primary" :aria-label="'保留 ' + reviewDocumentLabel(selectedReview, 'new')" @click="decideReview(selectedReview, 'keep_new')">保留此版本</el-button>
            </section>
            <section>
              <label>{{ reviewDocumentLabel(selectedReview, 'old') }}</label>
              <div class="source-content"><template v-for="(part, index) in quoteSegments(reviewContent(selectedReview, 'old'), reviewQuote(selectedReview, 'old'))" :key="`old-${index}`"><mark v-if="part.highlighted">{{ part.text }}</mark><template v-else>{{ part.text }}</template></template></div>
              <el-button type="primary" :aria-label="'保留 ' + reviewDocumentLabel(selectedReview, 'old')" @click="decideReview(selectedReview, 'keep_existing')">保留此版本</el-button>
            </section>
          </div>
        </div>
      </template>
    </el-drawer>
    <el-dialog v-model="scanProgressVisible" title="维护扫描进度" width="520px" :close-on-click-modal="true" :close-on-press-escape="true" :show-close="true">
      <div class="scan-dialog-copy">{{ dashboard.scan?.phase_label || (dashboard.scan?.running ? '正在准备扫描' : '扫描已结束') }}</div>
      <el-progress :percentage="dashboard.scan?.percent || 0" :status="dashboard.scan?.status === 'failed' ? 'exception' : dashboard.scan?.running ? undefined : 'success'" :stroke-width="12" />
      <div class="scan-dialog-meta"><span>{{ dashboard.scan?.completed || 0 }} / {{ dashboard.scan?.total || 0 }} 篇</span><span>成功 {{ dashboard.scan?.succeeded || 0 }} · 失败 {{ dashboard.scan?.failed || 0 }}</span></div>
      <el-alert v-if="dashboard.scan?.error" :title="dashboard.scan.error" type="error" show-icon :closable="false" />
      <template #footer><el-button @click="scanProgressVisible = false">关闭</el-button></template>
    </el-dialog>
  </div>
</template>
