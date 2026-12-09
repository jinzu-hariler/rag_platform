---
name: rag-platform-phase2-optimization
description: Plan, implement, and accept the second optimization phase of the DocFlow knowledge management platform, including claim lifecycle consistency, upload-time conflict checks, bounded parallel uploads, TOS-to-knowledge-base deletion reconciliation, and frontend/backend separation.
---

# 文枢平台二阶段优化

用于处理第二阶段的平台一致性与架构优化。先读取仓库 [AGENTS.md](../../../AGENTS.md)、[agent.md](../../../agent.md) 的相关现状，以及现有 [平台维护 skill](../rag-platform-maintenance/SKILL.md)。本 skill 聚焦新增的二阶段范围，不替代现有平台维护流程。

| 阶段 | 手册 | 交付物 |
| --- | --- | --- |
| 规划 | [planning.md](references/planning.md) | 现状证据、分阶段路线、边界决定、依赖及验收矩阵 |
| 执行 | [execution.md](references/execution.md) | 小批实现、数据兼容、回退点、真实联调记录 |
| 验收 | [acceptance.md](references/acceptance.md) | 基于真实文件与隔离资源的逐项结果和证据 |

## 范围

- 文件软删除、恢复与事实声明的生命周期一致；活动态统计只计入当前可见文件对应的声明。
- 上传时异步执行重复与冲突预检，预检发生在周期性增量／全量健康扫描之外；健康扫描保留为存量对账和修复工具。
- 多文件上传采用持久任务和有上限的并发，不以浏览器请求生命周期作为任务生命周期。
- 对 TOS 知识小桶与火山知识库的删除进行可追踪的撤回对账，仅处置台账能证明由本平台管理的远端文档。
- 在 API 契约稳定后逐步分离前端与后端构建、运行和部署边界。

## 跨阶段规则

- 报告中的列表数量、用户观察和预期行为先作为待验证现象；结论要由实际 API、数据库、TOS 和火山状态支持。
- 事实声明、逻辑文件、文件版本、TOS 对象和远端知识库文档各有稳定身份与生命周期，不以文件名推断关联。
- 默认删除是可恢复的业务删除。它使文件及其声明从活动列表和活动统计中消失，但保留审计与恢复依据。恢复文件时恢复声明的可见性；是否重新发布到远端仍由发布流程决定。
- 自动冲突判断不得因相似度或模型判断而合并、永久删除、撤回已发布版本。事实差异和证据不足遵循既有人工审核边界。
- 远端撤回以显式删除记录或完整、成功且范围受限的对象清单差异为依据。列表失败、分页未完成、权限不足或所有权不明时不得据此批量删除。
- 保留现有 SQLite/PostgreSQL 部署兼容、原件、历史版本、发布资产和用户已有更改。实施时按 [平台维护实施手册](../rag-platform-maintenance/references/implementation.md) 检查调用方、旧入口和附近可再生残留。
- 使用真实文件和隔离数据库／云端资源验收；不可用 mock 代替真实联调。没有隔离目标时，不对正式台账、生产 TOS 对象或正式知识库执行有写入或删除影响的验收。
