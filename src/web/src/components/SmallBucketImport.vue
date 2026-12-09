<script setup>
import { onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { apiFetch } from '../api.js'
const emit = defineEmits(['changed'])
const result = ref({ items: [] }), busy = ref(false), error = ref('')
function status(row) {
  if (row.tracked_status === 'succeeded') return '已发布'
  return ({ normal: '扫描通过，待同步', pending_review: '待人工审批', duplicate: '重复，未发布', scan_error: '扫描失败', unscanned: '已纳管，待扫描' })[row.adoption_status] || (row.supported ? '可导入' : '暂不支持格式')
}
async function api(path, body) {
  const response = await apiFetch(`/api/knowledge/import${path}`, body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {})
  const data = await response.json()
  if (!response.ok) throw new Error(data.detail || '读取失败')
  return data
}
async function reload(more = false) {
  busy.value = true; error.value = ''
  try { const data = await api(more ? `?continuation_token=${encodeURIComponent(result.value.next_token)}` : ''); result.value = { ...data, items: more ? [...result.value.items, ...data.items] : data.items } }
  catch (err) { error.value = err.message }
  finally { busy.value = false }
}
async function adopt(row) {
  busy.value = true
  try {
    const checked = await api('/preflight', { key: row.key })
    await ElMessageBox.confirm(`文件：${row.key}\n大小：${checked.size} 字节\n将纳入本地健康扫描，通过门禁后才能发布。原对象不会被删除或覆盖。`, '确认导入知识文档')
    const data = await api('', { key: row.key, etag: checked.etag })
    ElMessage.success(data.message); emit('changed'); await reload()
  } catch (err) { if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message) }
  finally { busy.value = false }
}
onMounted(() => reload())
defineExpose({ reload })
</script>
<template>
  <section class="content-panel small-import" v-loading="busy">
    <div class="panel-heading">
      <div><h2>从知识小桶导入</h2><p>仅显示 {{ result.bucket || '当前桶' }}/{{ result.prefix || '知识发布区' }}/ · 导入 → 健康扫描 → 通过后「立即同步」</p></div>
      <el-button @click="reload()">刷新对象</el-button>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <el-table :data="result.items" row-key="key" empty-text="知识小桶前缀中没有对象">
      <el-table-column prop="key" label="对象路径" min-width="300" show-overflow-tooltip />
      <el-table-column prop="size" label="字节" width="100" />
      <el-table-column prop="last_modified" label="修改时间" min-width="180" />
      <el-table-column label="状态" width="150"><template #default="{ row }">{{ status(row) }}</template></el-table-column>
      <el-table-column label="操作" width="160"><template #default="{ row }"><el-button text type="primary" :disabled="!row.supported" @click="adopt(row)">{{ row.tracked_status === 'succeeded' ? '核对已有发布' : '预检并纳管' }}</el-button></template></el-table-column>
    </el-table>
    <el-button v-if="result.next_token" class="load-more" @click="reload(true)">加载更多</el-button>
  </section>
</template>
<style scoped>.small-import{margin:20px 0}.load-more{margin-top:16px}.panel-heading p{overflow-wrap:anywhere}</style>
