<script setup>
defineProps({ group: { type: Object, required: true } })
const emit = defineEmits(['action'])
</script>

<template>
  <div class="file-actions">
    <el-button v-if="group.current.archive_url" type="primary" plain tag="a" :href="group.current.archive_url">
      {{ group.kind === 'media' ? '下载媒体包' : '下载正文' }}
    </el-button>
    <el-button text @click="emit('action', 'edit', group.current)">编辑</el-button>
    <el-button v-if="group.kind === 'media' && group.health === 'pending_review'" text type="success" @click="emit('action', 'approve', group)">确认此版</el-button>
    <el-button text type="danger" @click="emit('action', 'remove', group.current)">删除</el-button>
    <el-button v-if="group.kind === 'knowledge_base'" text @click="emit('action', 'scan', group.current.knowledge_document)">扫描</el-button>
  </div>
</template>

<style scoped>
.file-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.file-actions .el-button + .el-button { margin-left: 0; }
</style>
