---
name: rag-platform-maintenance
description: Plan, implement, or accept changes to this repository's DocFlow and Screen document management, including intake records, versioned media downloads, TOS publishing, Ark knowledge import, and document duplicate detection.
---

# 文枢管理平台维护

先读仓库的 [AGENTS.md](../../../AGENTS.md) 和 [agent.md](../../../agent.md) 的相关部分，确认目标阶段和本次范围。按任务加载对应手册。

| 阶段 | 何时使用 | 交付物 |
| --- | --- | --- |
| [规划](references/planning.md) | 评估问题、安排先后、选择方案或明确验收目标 | 现状证据、改造范围、依赖、验收矩阵和待确认项 |
| [实施](references/implementation.md) | 用户要求修改平台或完成某个阶段 | 小步改动、过渡方案、运行验证和移交信息 |
| [验收](references/acceptance.md) | 用户要求复核结果，或实施完成后核对场景 | 按用例记录的通过、失败和未执行证据 |

仅规划时读取规划手册，按需参照验收矩阵定义交付条件。实施时同时读取对应验收用例，便于在同一批改动完成自测。独立验收时先读取验收手册和被验收范围，实测结果单独记录。

## 跨阶段约定

- 沿浏览器入口、接口和实际台账核对现状。把代码推断与实测结果分开记录。
- 分别跟踪录入、健康、发布状态及当前生效版本。原件、历史资产和外部对象保留自己的身份及引用。
- 用真实文件联调，云端写入和清理由本次任务的环境与范围约束。按仓库规则清理改动附近已证实无用的代码或文件。
