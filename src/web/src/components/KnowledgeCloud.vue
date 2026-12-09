<script setup>
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { apiFetch } from '../api.js'

const cloud = ref({ connected: false, items: [], total: 0 })
const loading = ref(false)
const searching = ref(false)
const query = ref('')
const results = ref(null)
const searchError = ref('')
const documentQuery = ref('')
const appliedDocumentQuery = ref('')
const pageSize = 20
let listSequence = 0

async function request(url, options = {}) {
  const response = await apiFetch(url, { cache: 'no-store', ...options })
  const data = await response.json()
  if (!response.ok) throw new Error(data.detail || `请求失败：${response.status}`)
  return data
}
async function reload(offset = cloud.value.offset || 0, searchTerm = appliedDocumentQuery.value) {
  const sequence = ++listSequence
  loading.value = true
  try {
    const params = new URLSearchParams({ offset: String(offset), limit: String(pageSize), q: searchTerm })
    const data = await request(`/api/knowledge/cloud?${params}`)
    if (sequence === listSequence) cloud.value = data
  } catch (error) {
    if (sequence === listSequence) cloud.value = { connected: false, items: [], total: 0, error: error.message }
  } finally { if (sequence === listSequence) loading.value = false }
}
function searchDocuments() {
  appliedDocumentQuery.value = documentQuery.value.trim()
  reload(0, appliedDocumentQuery.value)
}
function changeDocumentPage(page) { reload((page - 1) * pageSize) }
async function search() {
  if (!query.value.trim()) { ElMessage.warning('请输入检索问题'); return }
  searching.value = true
  searchError.value = ''
  results.value = null
  try {
    results.value = (await request('/api/knowledge/cloud/search', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ query: query.value }),
    })).items
  } catch (error) { searchError.value = error.message }
  finally { searching.value = false }
}
defineExpose({ reload })
onMounted(() => reload(0))
</script>

<template>
  <section class="content-panel cloud-panel" v-loading="loading">
    <div class="cloud-heading"><div><h2>云端知识库连接</h2><p>实时读取知识库，不是本地发布记录；此处刷新不会修改云端文档。</p></div><div><el-tag :type="loading ? 'info' : cloud.connected ? 'success' : 'danger'">{{ loading ? '正在验证' : cloud.connected ? '已连接 · 知识库 API 验证成功' : '未连接' }}</el-tag><el-button :loading="loading" @click="reload()">刷新云端</el-button></div></div>
    <el-alert v-if="cloud.error" :title="cloud.error" type="error" :closable="false" show-icon />
    <template v-if="cloud.connected">
      <dl><div><dt>知识库</dt><dd>{{ cloud.name }}</dd></div><div><dt>项目</dt><dd>{{ cloud.project }}</dd></div><div><dt>知识库 ID</dt><dd>{{ cloud.resource_id }}</dd></div><div><dt>云端文档</dt><dd>{{ cloud.total }} 篇</dd></div></dl>
      <div class="cloud-list-toolbar">
        <el-input v-model="documentQuery" clearable maxlength="200" placeholder="搜索文档名称、TOS 路径或文档 ID" aria-label="搜索云端文档" @keyup.enter="searchDocuments" @clear="searchDocuments" />
        <el-button type="primary" :loading="loading" @click="searchDocuments">搜索文档</el-button>
      </div>
      <p class="cloud-list-count">{{ appliedDocumentQuery ? `“${appliedDocumentQuery}” 的搜索结果` : '云端文档' }} · 共 {{ cloud.total }} 篇</p>
      <el-table :data="cloud.items" row-key="doc_id" :empty-text="appliedDocumentQuery ? '没有匹配的云端文档' : '云端知识库暂无文档'">
        <el-table-column prop="name" label="云端文档" min-width="280" show-overflow-tooltip />
        <el-table-column label="解析状态" width="130"><template #default="{ row }"><el-tag :type="String(row.process_status) === '0' ? 'success' : String(row.process_status) === '1' ? 'danger' : 'info'">{{ String(row.process_status) === '0' ? '处理完成' : String(row.process_status) === '1' ? '解析失败' : '处理中/未知' }}</el-tag></template></el-table-column>
        <el-table-column prop="tos_path" label="TOS 来源路径" min-width="330" show-overflow-tooltip />
      </el-table>
      <div class="cloud-pagination">
        <span v-if="cloud.total">显示 {{ cloud.offset + 1 }}–{{ Math.min(cloud.offset + cloud.items.length, cloud.total) }} / {{ cloud.total }} 篇</span>
        <el-pagination v-if="cloud.total > pageSize" :current-page="Math.floor((cloud.offset || 0) / pageSize) + 1" :page-size="pageSize" :total="cloud.total" layout="prev, pager, next, jumper" @current-change="changeDocumentPage" />
      </div>
      <h3>真实检索测试</h3><p>返回云端切片原文，不生成模型回答，不修改现有文档。</p>
      <div class="cloud-search"><el-input v-model="query" maxlength="1000" placeholder="例如：Instagram 红人营销怎么找红人？" aria-label="知识库检索问题" @keyup.enter="search" /><el-button type="primary" :loading="searching" @click="search">检索知识库</el-button></div>
      <el-alert v-if="searchError" :title="searchError" type="error" :closable="false" />
      <p v-if="results && !results.length">检索成功，但没有命中切片。</p>
      <details v-for="(item, index) in results || []" :key="item.id" :open="index === 0"><summary>{{ item.document || '未命名文档' }} · 得分 {{ Number(item.score || 0).toFixed(3) }}</summary><pre>{{ item.content }}</pre></details>
    </template>
  </section>
</template>

<style scoped>
.cloud-panel { padding: 22px; }
.cloud-heading, .cloud-search, .cloud-list-toolbar, .cloud-pagination, dl { display: flex; align-items: center; gap: 16px; flex-wrap: wrap; }
.cloud-heading { justify-content: space-between; }
.cloud-heading .el-tag { margin-right: 12px; }
.cloud-list-toolbar { margin-top: 24px; gap: 9px; }
.cloud-list-toolbar .el-input { flex: 1; max-width: 460px; min-width: 220px; }
.cloud-list-count { margin: 10px 0; }
.cloud-pagination { justify-content: space-between; margin-top: 12px; }
.cloud-pagination > span { color: #71717a; font-size: 12px; }
h2 { margin: 0; font-size: 18px; }
h3 { margin-bottom: 6px; font-size: 15px; }
p, dt { color: #657780; font-size: 12px; line-height: 1.6; }
dl { gap: 30px; }
dd { margin: 5px 0 0; overflow-wrap: anywhere; }
.cloud-search .el-input { flex: 1; min-width: 200px; }
details { margin-top: 12px; padding: 12px; border: 1px solid #e5ebf0; border-radius: 6px; }
summary { cursor: pointer; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 400px; overflow-y: auto; line-height: 1.7; font-family: inherit; }
</style>
