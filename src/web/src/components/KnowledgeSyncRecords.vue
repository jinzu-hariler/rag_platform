<script setup>
import { computed, ref } from 'vue'
const props = defineProps({ items: { type: Array, default: () => [] } })
defineEmits(['manage'])
const scope = ref('current')
const current = computed(() => props.items.filter(row => row.is_current))
const missing = computed(() => current.value.filter(row => row.tos_state === 'missing' || row.knowledge_state === 'missing').length)
const rows = computed(() => props.items.filter(row => scope.value === 'history' ? !row.is_current : row.is_current && (scope.value !== 'cloud' || ['present', 'processing', 'failed'].includes(row.knowledge_state))))
const phaseLabels = {
  awaiting_extraction: '待健康扫描', pending_extraction: '待字段抽取', pending_review: '待人工审批',
  blocked: '门禁未通过', ready_to_sync: '待发布', uploading: '上传中', registered: '已登记，待解析',
  succeeded: '已发布', cloud_missing: '云端资产缺失', pending_delete: '待清理', deleted: '已退役', failed: '发布失败',
}
const assetLabels = { present: '存在', missing: '已缺失', unknown: '未核实', not_recorded: '无对象记录', not_registered: '无关联发布', processing: '解析中', failed: '解析失败' }
function type(state) { return ({ present: 'success', succeeded: 'success', missing: 'danger', cloud_missing: 'danger', failed: 'danger', blocked: 'warning', processing: 'warning', pending_review: 'warning' })[state] || 'info' }
function version(value) { return String(value || '').match(/:v(\d+)$/)?.[1] || '—' }
function time(value) { return value ? new Date(value).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) : '—' }
</script>

<template>
  <section class="content-panel sync-records">
    <div class="panel-heading"><div><h2>文档发布记录</h2><p>数据库保存文件、版本与发布状态。云端实际文档见上方实时列表。</p></div><el-button plain @click="$emit('manage')">查看录入记录</el-button></div>
    <div class="sync-records-toolbar"><el-radio-group v-model="scope" size="small" aria-label="发布记录范围"><el-radio-button value="current">当前版本</el-radio-button><el-radio-button value="cloud">云端已存在</el-radio-button><el-radio-button value="history">历史记录</el-radio-button></el-radio-group><span>{{ rows.length }} 个版本 · {{ scope === 'history' ? '历史任务结果，云端状态未核实' : '云端状态为本次读取时的结果' }}</span></div>
    <el-alert v-if="missing && scope === 'current'" :title="`${missing} 个本地版本的云端文件或知识库文档已缺失。历史记录仍保留；是否能重新发布取决于当前健康门禁。`" type="warning" :closable="false" show-icon />
    <el-table :data="rows" row-key="version_id" empty-text="此范围下没有文档记录">
      <el-table-column prop="filename" label="文件名称" min-width="300" show-overflow-tooltip />
      <el-table-column label="版本" width="75"><template #default="{ row }">v{{ version(row.version_id) }}</template></el-table-column>
      <el-table-column label="发布阶段" width="145"><template #default="{ row }"><el-tag :type="type(row.status)" effect="plain">{{ phaseLabels[row.status] || row.status }}</el-tag></template></el-table-column>
      <el-table-column label="TOS 文件" width="115"><template #default="{ row }"><el-tag :type="type(row.tos_state)" effect="plain">{{ assetLabels[row.tos_state] || '未核实' }}</el-tag></template></el-table-column>
      <el-table-column label="知识库文档" width="130"><template #default="{ row }"><el-tag :type="type(row.knowledge_state)" effect="plain">{{ assetLabels[row.knowledge_state] || '未核实' }}</el-tag></template></el-table-column>
      <el-table-column label="说明" min-width="240" show-overflow-tooltip><template #default="{ row }">{{ [row.reason, row.verification_error].filter(Boolean).join('；') || (row.checked_at ? '已核对当前云端状态' : '仅展示本地任务记录，云端状态未核实') }}</template></el-table-column>
      <el-table-column label="详情" width="80" fixed="right"><template #default="{ row }"><el-popover placement="left" :width="360" trigger="click"><template #reference><el-button text type="primary" size="small">查看</el-button></template><dl class="sync-record-detail"><dt>文档 ID</dt><dd>{{ row.document_id }}</dd><dt>版本 ID</dt><dd>{{ row.version_id }}</dd><dt>对象路径</dt><dd>{{ row.object_key || '无对象记录' }}</dd><dt>远端文档 ID</dt><dd>{{ row.remote_document_id || '无关联发布' }}</dd><dt>最近成功同步（北京时间）</dt><dd>{{ time(row.last_synced_at) }}</dd><dt>本次云端核对（北京时间）</dt><dd>{{ time(row.checked_at) }}</dd><dt>台账记载的任务结果</dt><dd>{{ phaseLabels[row.recorded_status] || row.recorded_status }}</dd></dl></el-popover></template></el-table-column>
    </el-table>
  </section>
</template>

<style scoped>
.sync-records { overflow: hidden; min-width: 0; }
.panel-heading { align-items: center; flex-wrap: wrap; gap: 12px; }
.panel-heading p { line-height: 1.7; }
.sync-records-toolbar { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; padding: 0 20px 16px; }
.sync-records-toolbar > span { font-size: 12px; color: #7b8c99; }
.sync-records > .el-alert { margin: 0 16px 16px; width: auto; }
.sync-record-detail { margin: 0; }
.sync-record-detail dt { color: #81909c; font-size: 12px; margin-top: 12px; }
.sync-record-detail dt:first-child { margin-top: 0; }
.sync-record-detail dd { margin: 4px 0 0; color: #334c62; overflow-wrap: anywhere; font-size: 12px; }
</style>
