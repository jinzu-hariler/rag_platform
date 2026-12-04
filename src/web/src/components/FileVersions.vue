<script setup>
defineProps({ group: Object, stamp: Function, label: Function })
const emit = defineEmits(['inspect', 'rollback'])
</script>

<template>
  <div class="version-cards">
    <article v-for="version in group.versions" :key="version.version_id" class="version-card">
      <div>
        <b>v{{ version.version_number }}</b>
        <el-tag v-if="version.is_current" size="small" effect="plain">最新录入</el-tag>
        <el-tag v-if="version.version_id === group.published_version_id" size="small" type="success">正在生效</el-tag>
        <el-tag v-if="version.duplicate_of_version_number" size="small" type="warning">历史重复 · 同 v{{ version.duplicate_of_version_number }}</el-tag>
        <p>{{ stamp(version.created_at) }} · {{ label(version.record_state) }}</p>
        <small>{{ version.version_id }}</small>
      </div>
      <div class="version-actions">
        <el-button text @click="emit('inspect', group, version)">查看 / 对比</el-button>
        <el-button v-if="version.archive_url" tag="a" :href="version.archive_url" text type="primary">{{ group.kind === 'media' ? '下载该版媒体包' : '下载该版正文' }}</el-button>
        <el-button text :disabled="version.is_current" @click="emit('rollback', group, version)">恢复为新版本</el-button>
      </div>
    </article>
  </div>
</template>

<style scoped>
.version-cards { padding: 12px 28px; background: #f7f9fd; }
.version-card { padding: 16px 12px; border-bottom: 1px solid #e5eaf2; display: flex; justify-content: space-between; gap: 14px; }
.version-card p { color: #64748b; font-size: 13px; }
.version-card small { display: block; color: #75849a; font-size: 12px; overflow-wrap: anywhere; }
.version-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.version-actions .el-button + .el-button { margin-left: 0; }
@media (max-width: 768px) {
  .version-cards { padding: 8px; }
  .version-card { flex-direction: column; padding: 14px 0; }
}
</style>
