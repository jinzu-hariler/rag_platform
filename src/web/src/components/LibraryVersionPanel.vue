<script setup>
import { onMounted, onUnmounted, ref } from 'vue'
import { Document, Download } from '@element-plus/icons-vue'
import { apiFetch, apiUrl } from '../api.js'
import UnifiedDiff from './UnifiedDiff.vue'
const props = defineProps({ group: Object, version: Object })
const manifest = ref(null), error = ref(''), busy = ref(false), asset = ref(null), text = ref(''), diff = ref(''), comparing = ref(false), other = ref('')
const controller = new AbortController()
let previewSequence = 0, diffSequence = 0
function base() { return `/api/library/${props.group.kind}/${encodeURIComponent(props.group.document_id)}/${encodeURIComponent(props.version.version_id)}` }
async function get(path, json = true) {
  const response = await apiFetch(path, { signal: controller.signal, cache: 'no-store' })
  if (!response.ok) { const result = await response.json().catch(() => ({})); throw new Error(result.detail || `请求失败（${response.status}）`) }
  return json ? response.json() : response.text()
}
async function preview(item) {
  const token = ++previewSequence
  asset.value = item; text.value = ''; error.value = ''; busy.value = false
  if (item.preview_type === 'text') {
    busy.value = true
    try {
      const result = await get(item.preview_url, item.role !== 'original')
      if (token === previewSequence) text.value = item.role === 'original' ? result : result.content
    } catch (err) { if (err.name !== 'AbortError' && token === previewSequence) error.value = err.message }
    finally { if (token === previewSequence) busy.value = false }
  }
}
async function load() {
  busy.value = true; error.value = ''
  try { manifest.value = await get(base()); const first = manifest.value.assets.find(a => a.available && a.preview_type !== 'download'); if (first) await preview(first) }
  catch (err) { if (err.name !== 'AbortError') error.value = err.message }
  finally { busy.value = false }
}
async function compare() {
  const token = ++diffSequence
  if (!other.value) { diff.value = ''; comparing.value = false; return }
  comparing.value = true
  try {
    const data = await get(`/api/files/${props.group.kind}/${encodeURIComponent(props.group.document_id)}/${encodeURIComponent(props.version.version_id)}/compare?other_version_id=${encodeURIComponent(other.value)}`)
    if (token === diffSequence) diff.value = data.diff || '正文完全一致'
  } catch (err) { if (err.name !== 'AbortError' && token === diffSequence) error.value = err.message }
  finally { if (token === diffSequence) comparing.value = false }
}
function size(bytes) { return bytes == null ? '大小未登记' : bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} KB` }
const zones = { raw: '原件区（对应大桶）', working: '数据库 · 版本正文', small: '发布区（对应小桶）' }
const states = { unscanned: '待健康检查', pending_review: '待人工审核', processed: '已确认', active: '待检查', ready: '健康门禁通过', normal: '健康门禁通过', duplicate: '重复候选', conflict: '存在冲突', scan_error: '检查失败' }
onMounted(load)
onUnmounted(() => { controller.abort(); previewSequence++; diffSequence++ })
</script>

<template>
  <section class="version-panel" v-loading="busy">
    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false"><el-button text @click="load">重试</el-button></el-alert>
    <template v-if="manifest">
      <div class="version-state"><el-tag effect="plain" type="info">{{ states[manifest.state] || manifest.state }}</el-tag><span v-if="manifest.restored_from_version_id">从历史版本恢复，重新检查后发布</span></div>
      <p class="version-state">以下是同一版本的原件、正文与发布产物，不是多个版本。</p>
      <div class="asset-directory">
        <article v-for="item in manifest.assets" :key="item.role" :class="{ selected: asset?.role === item.role }">
          <el-icon><Document /></el-icon><div><b>{{ item.filename }}</b><small>{{ item.label }} · {{ zones[item.zone] }} · {{ size(item.size_bytes) }}</small></div>
          <div class="asset-actions"><el-button v-if="item.available && item.preview_type !== 'download'" text @click="preview(item)">预览</el-button><el-button v-if="item.available" tag="a" :href="apiUrl(item.download_url)" text type="primary"><el-icon><Download /></el-icon>下载</el-button><span v-else>{{ item.unavailable_reason || (item.tos_uri ? '仅登记路径' : item.zone === 'small' ? '尚未发布' : '未保留') }}</span></div>
        </article>
      </div>
      <section v-if="asset" class="asset-preview"><header><b>{{ asset.role === 'original' ? '原件预览' : '正文预览' }}</b><span>{{ asset.filename }}</span></header><template v-if="asset.preview_type === 'pdf'"><div class="pdf-fallback">如浏览器不支持内嵌 PDF，可<a :href="apiUrl(asset.preview_url)" target="_blank" rel="noopener">单独打开</a>或下载原件查看。</div><iframe :src="apiUrl(asset.preview_url)" :title="asset.filename" class="pdf-preview"></iframe></template><div v-else-if="asset.preview_type === 'image'" class="image-preview"><img :src="apiUrl(asset.preview_url)" :alt="asset.filename" /></div><pre v-else>{{ text || (busy ? '加载中…' : '此版本正文为空') }}</pre></section>
      <section class="version-compare"><h4>版本正文差异</h4><el-select v-model="other" aria-label="选择对比版本" placeholder="选择另一版本对比" clearable @change="compare"><el-option v-for="item in group.versions.filter(v => v.version_id !== version.version_id)" :key="item.version_id" :value="item.version_id" :label="`v${item.version_number}${item.is_current ? ' · 最新' : ''}`" /></el-select><UnifiedDiff v-if="other" v-loading="comparing" :text="diff || '正在计算差异…'" /></section>
      <details class="storage-map"><summary>查看存储与发布映射</summary><p>业务目录不等于 TOS 物理目录。大桶、小桶是原件区和发布区的逻辑称呼，也可以是同一桶的不同前缀。以下云端路径来自台账，未做实时存活检查。</p><dl v-for="item in manifest.assets" :key="item.role"><dt>{{ zones[item.zone] }}</dt><dd>{{ item.tos_uri || (item.zone === 'working' ? '保存在数据库的此版本正文' : '尚未登记云端副本') }}</dd><dd v-if="item.storage === 'database'" class="storage-hint">数据库已保留，可独立下载{{ item.role === 'original' ? '原件' : item.role === 'package' ? '交付包' : '正文' }}</dd></dl><dl v-if="manifest.knowledge"><dt>火山知识库（发布记录）</dt><dd>任务状态：{{ manifest.knowledge.status }} · 远端文档：{{ manifest.knowledge.remote_document_id || '尚未登记' }}</dd></dl><small>文档身份 {{ group.document_id }}<br>版本身份 {{ version.version_id }}</small></details>
    </template>
  </section>
</template>

<style scoped>
.version-state { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 15px; }.version-state > span { color: #8a9ab0; font-size: 11px; }.asset-directory { border: 1px solid #e2e9f2; border-radius: 9px; overflow: hidden; }.asset-directory article { display: flex; align-items: center; gap: 10px; padding: 15px 12px; border-bottom: 1px solid #eaf0f7; }.asset-directory article:last-child { border: 0; }.asset-directory article.selected { background: #f7faff; }.asset-directory article > .el-icon { font-size: 24px; color: #87a5d0; flex-shrink: 0; }.asset-directory article > div:not(.asset-actions) { min-width: 0; flex: 1; }.asset-directory b { color: #425a79; font-size: 12px; font-weight: 600; overflow-wrap: anywhere; display: block; line-height: 1.7; }.asset-directory small { display: block; color: #96a4b8; font-size: 10px; margin-top: 3px; }.asset-actions { display: flex; align-items: center; gap: 2px; flex-shrink: 0; }.asset-actions .el-button + .el-button { margin-left: 0; }.asset-actions > span { color: #9aabc0; font-size: 11px; }
.asset-preview { border: 1px solid #e2e9f2; border-radius: 9px; margin-top: 18px; overflow: hidden; }.asset-preview header { background: #f8fafd; padding: 12px 15px; border-bottom: 1px solid #e8edf5; color: #657b97; font-size: 11px; display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }.asset-preview header span { color: #91a1b7; overflow-wrap: anywhere; }.asset-preview pre, .version-compare pre { white-space: pre-wrap; overflow-wrap: anywhere; padding: 16px; margin: 0; max-height: 430px; overflow: auto; font: 12px/1.9 ui-monospace, Consolas, monospace; color: #4f647d; }.pdf-preview { width: 100%; height: 520px; border: 0; display: block; }.image-preview { text-align: center; padding: 16px; max-height: 520px; overflow: auto; }.image-preview img { max-width: 100%; }
.version-compare { margin: 22px 0; }.version-compare h4 { font-size: 12px; color: #657b97; margin-bottom: 12px; }.version-compare .el-select { width: 230px; }.version-compare pre { background: #f8fafd; border: 1px solid #e3eaf4; border-radius: 8px; margin-top: 10px; }.storage-map { color: #8495ab; font-size: 11px; line-height: 1.9; border-top: 1px solid #e5ebf4; padding-top: 17px; }.storage-map summary { cursor: pointer; color: #5e7898; font-size: 12px; }.storage-map p { margin: 12px 0; }.storage-map dl { border-left: 2px solid #d7e4f7; padding-left: 12px; }.storage-map dt { color: #5d7693; }.storage-map dd { margin: 4px 0 0; overflow-wrap: anywhere; }.storage-map .storage-hint { color: #418b7d; }.storage-map > small { display: block; overflow-wrap: anywhere; color: #a0aec0; font-size: 10px; }
.pdf-fallback { padding: 10px 15px; font-size: 11px; line-height: 1.8; color: #8a9db5; background: #fbfcfe; }.pdf-fallback a { color: #5284c5; margin: 0 3px; }
@media (max-width: 650px) { .asset-directory article { flex-wrap: wrap; }.asset-actions { width: 100%; justify-content: flex-end; }.pdf-preview { height: 400px; } }
</style>
