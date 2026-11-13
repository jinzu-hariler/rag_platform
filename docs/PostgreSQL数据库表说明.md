# PostgreSQL 数据库表说明

这份文档说明维护系统在 PostgreSQL 中保存了什么数据，以及每个字段的用途。

## 先用一句话理解

系统把一篇文章拆成了几层：

```mermaid
flowchart LR
    A[原始文件] --> B[documents 文档目录]
    B --> C[document_versions 文档快照]
    C --> D[claims 声明台账]
    D --> E[claim_relations 声明关系]
    D --> F[review_tasks 人工审批任务]
    C --> G[claim_extractions 抽取记录]
    H[维护扫描] --> I[maintenance_runs 扫描进度]
```

- `documents`：系统知道有哪些文章，以及每篇文章当前是什么状态。
- `document_versions`：保存文章每次修改后的完整快照，保证旧版本不会被覆盖。
- `claims`：从文章中抽出来的、可以单独判断的事实声明。这是维护系统最重要的业务表。
- `claim_relations`：记录声明之间是重复、冲突、支持还是替代关系。
- `review_tasks`：模型拿不准的声明或关系，进入人工审批队列。
- `claim_extractions`：记录某个版本是否已经做过声明抽取，主要用于避免重复调用模型。
- `maintenance_runs`：记录全量、增量、批量扫描的进度，主要服务于 UI 进度条。

## 当前数据库概况

当前 PostgreSQL 有 7 张系统表，另外有 1 张带日期的维护备份表。7 张系统表中，5 张是主要业务表，2 张是过程记录表。

以下是本次整理时查询到的数量，数量会随着扫描和新增文件变化：

| 表 | 当前数量 | 是否主要业务表 | 用途 |
| --- | ---: | --- | --- |
| `documents` | 725 | 是 | 当前原始文档目录 |
| `document_versions` | 733 | 是 | 文档历史版本 |
| `claims` | 934 | 是 | 声明台账 |
| `claim_relations` | 1 | 是 | 声明之间的关系 |
| `review_tasks` | 10 | 是 | 待处理或已处理的人工审批任务 |
| `claim_extractions` | 60 | 否，过程记录 | 版本抽取记录 |
| `maintenance_runs` | 30 | 否，运行记录 | 扫描任务进度和结果 |
| `screen_maintenance_backup_20261110` | 725 | 否，备份表 | 某次维护前的文档状态备份 |

`documents` 和 `document_versions` 数量不一定相等。一个文档可以有多个版本，所以 725 篇文档有 733 个版本是正常的。

## 一、`documents`：文档目录表

这张表对应 `original_knowledge` 中的文件。一行代表一个稳定的文档，不是一个版本。

### 字段说明

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `doc_id` | `text` | 文档稳定编号。由相对路径计算得到；同一个路径通常保持不变。代码和表之间用它关联文档。页面一般不直接展示它。 |
| `relative_path` | `text` | 文件相对于 `original_knowledge` 的路径，例如 `行业新闻/文章.md`。也是文档的唯一路径。 |
| `name` | `text` | 文件名，例如 `文章.md`，用于页面显示和快速识别。 |
| `content_hash` | `text` | 当前文件内容的 SHA-256 哈希。扫描时用它判断文件内容是否真的发生变化。 |
| `size_bytes` | `bigint` | 当前文件大小，单位是字节。用于辅助判断文件变化。 |
| `mtime_ns` | `bigint` | 当前文件的修改时间，单位是纳秒。用于记录文件系统的修改时间。 |
| `lifecycle` | `text` | 文档生命周期：`active` 正常使用、`missing` 文件在目录中消失、`deleted` 已软删除。 |
| `version` | `integer` | 当前版本号，从 1 开始。文件内容变化时递增。 |
| `metadata_json` | `text` | JSON 格式的维护信息，例如维护标签、扫描时间、扫描错误、人工处理结果。它不是文章正文。 |
| `created_at` | `text` | 文档第一次进入目录台账的时间。 |
| `updated_at` | `text` | 文档目录记录最近一次更新的时间。 |
| `last_seen_at` | `text` | 最近一次扫描时在原始目录中看到该文件的时间。 |
| `deleted_at` | `text` | 软删除时间。为空表示没有软删除；超过 TTL 后才允许物理清理。 |

### `lifecycle` 怎么看

| 值 | 含义 | 是否参与当前维护和检索 |
| --- | --- | --- |
| `active` | 文件存在且正常使用 | 是 |
| `missing` | 数据库里有记录，但原始目录暂时找不到文件 | 否，等待恢复或人工处理 |
| `deleted` | 已软删除 | 否，可在 TTL 内恢复 |

### `metadata_json` 常见内容

页面上看到的“正常、冲突、重复、已被更替、扫描失败、未扫描”等维护标签，主要保存在这里。常见键包括：

| JSON 键 | 作用 |
| --- | --- |
| `maintenance_labels` | 文档维护标签数组，例如 `["normal"]` 或 `["conflict", "pending_review"]`。 |
| `maintenance_status` | 文档当前维护状态，例如 `normal`、`pending_review`、`scan_error`、`unscanned`。 |
| `maintenance_gate` | 是否可以直接进入知识库流程：`ready`、`pending_review` 或 `blocked`。 |
| `maintenance_needs_scan` | 是否要求下一次增量扫描重新处理。 |
| `maintenance_version` | 最近一次成功完成维护扫描的文档版本。 |
| `maintenance_scanned_at` | 最近一次成功扫描时间。 |
| `maintenance_error` | 最近一次扫描错误信息。 |
| `pending_review_count` | 当前关联的人工审批任务数量。 |
| `maintenance_manual_label` | 人工选择的标签，例如 `to_delete`。 |

## 二、`document_versions`：文档版本快照表

这张表保存每次进入台账时的完整文章内容。编辑文章不会覆盖旧正文，而是新增一行版本快照。

### 字段说明

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `version_id` | `text` | 版本稳定编号，格式类似 `doc_xxx:v2`。声明台账通过它知道声明来自哪一版文章。 |
| `doc_id` | `text` | 所属文档，对应 `documents.doc_id`。 |
| `version` | `integer` | 该文档的版本号，例如 1、2、3。与 `documents.version` 的当前值对应。 |
| `content_hash` | `text` | 这一版正文的 SHA-256 哈希。用于确认快照内容没有被悄悄替换。 |
| `content` | `text` | 这一版文章的完整正文。版本回滚和查看历史原文都依赖它。 |
| `metadata_json` | `text` | 保存创建这一版本时的文档元数据快照。 |
| `created_at` | `text` | 这一版快照写入数据库的时间。 |

### 为什么不能只保留最新正文

如果只保留最新内容，系统无法回答“以前为什么会得出那个结论”，也无法把旧声明标记为历史版本。版本快照用于：

- 对比新旧文章；
- 查看到某个时间点的原文；
- 回滚到旧版本；
- 为声明和人工审批提供可追溯来源。

## 三、`claims`：声明台账表

这是维护层的核心表。一行不是一篇文章，而是文章中一条可以单独判断的事实声明。

例如文章中写着：

> 2025 年中国市场的短视频广告预算占比持续上升。

系统可能保存为：

```text
subject = 中国市场短视频广告
predicate = 预算占比
object = 上升
valid_from = 2025-01-01
quote = 原文中的完整引用
```

### 字段说明

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `claim_id` | `text` | 声明稳定编号。每条抽取出来的声明都有自己的编号。 |
| `doc_id` | `text` | 声明来自哪篇文档。 |
| `version_id` | `text` | 声明来自该文档的哪一版。 |
| `source_chunk_id` | `text` | 声明来自文章的哪个切片，例如 `chunk_0001`。 |
| `quote` | `text` | 原文引用。用于人工查看证据，也用于工程化检查声明是否确实来自原文。 |
| `subject` | `text` | 声明的主体，例如某品牌、平台、政策或市场。 |
| `predicate` | `text` | 主体的关系或属性，例如“预算占比”“发布”“适用范围”。 |
| `object` | `text` | 关系对应的结论或值，例如“上升”“短视频平台”。 |
| `scope_json` | `text` | 其他适用条件，使用 JSON 保存，例如地区、目标、样本范围等补充范围。 |
| `market` | `text` | 市场或地域，例如“中国市场”“美国市场”。为空表示原文没有明确市场。 |
| `platform` | `text` | 平台或媒介，例如“抖音”“搜索广告”。为空表示没有明确平台。 |
| `objective` | `text` | 投放或业务目标，例如“品牌认知”“效果转化”。 |
| `comparison_key` | `text` | 系统生成的核心比较键，组合主体、关系、市场、平台和目标，用来快速找可能重复或冲突的声明。不是人工填写的备注。 |
| `valid_from` | `text` | 声明开始生效的日期。无法确定时为空。 |
| `valid_to` | `text` | 声明停止生效的日期。无法确定时为空。 |
| `published_at` | `text` | 来源文章发布日期。它表示文章什么时候发布，不一定等于事实什么时候生效。 |
| `observed_at` | `text` | 来源观察或数据采集时间。 |
| `decay_anchor` | `text` | 时间衰减的基准日期。系统会优先使用观察时间、发布日期等。 |
| `decay_anchor_source` | `text` | 说明衰减日期来自哪里，例如 `observed_at`、`published_at`、`filename_date` 或 `file_mtime`。 |
| `authority_level` | `text` | 来源权威级别，例如 `official`、`primary`、`research`、`media`、`expert`、`opinion`、`unknown`。用于排序和人工判断。 |
| `extraction_confidence` | `real` | 模型抽取这条声明的置信度，范围 0 到 1。它表示抽取质量，不表示事实已经被证实。 |
| `lifecycle_status` | `text` | 声明生命周期：`active` 当前有效、`historical` 历史事实、`superseded` 已被新声明替代、`retracted` 已撤回。 |
| `verification_status` | `text` | 核验状态：`verified` 已确认、`unverified` 尚未确认、`contested` 存在争议。 |
| `review_at` | `text` | 计划复查时间。当前可以为空。 |
| `notes` | `text` | 系统说明或人工备注，例如证据支持度、占位审核原因。 |
| `extracted_at` | `text` | 这条声明被抽取并写入台账的时间。 |

### 三个容易混淆的状态

`extraction_confidence`、`verification_status` 和 `lifecycle_status` 不是一回事：

- **置信度**：模型觉得自己有没有正确读懂原文。
- **核验状态**：这条声明有没有经过规则、来源或人工确认。
- **生命周期**：这条声明目前是有效、历史、被替代还是撤回。

例如：模型可以高置信度抽取出一条声明，但它仍然可能是 `unverified`；两篇高质量文章互相矛盾时，两条声明都可以是 `contested`。

## 四、`claim_relations`：声明关系表

这张表把两条声明连接起来。它用于表达“这两条声明之间有什么关系”，而不是直接删除其中一条。

### 字段说明

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `relation_id` | `text` | 关系编号。 |
| `source_claim_id` | `text` | 关系起点声明。维护流程中通常是新抽取声明。 |
| `target_claim_id` | `text` | 关系指向的另一条声明，通常是已有声明。 |
| `relation_type` | `text` | 关系类型：`supports` 支持、`contradicts` 冲突、`supersedes` 替代、`qualifies` 补充限定、`duplicate` 重复。 |
| `confidence` | `real` | 模型对这条关系判断的置信度，范围 0 到 1。 |
| `reason` | `text` | 模型或系统给出的判断理由，供人工审批参考。 |
| `created_at` | `text` | 关系写入时间。 |

### 关系不会直接等于最终裁决

例如模型判断两条声明可能冲突，系统会优先写入 `review_tasks` 等待人工确认。只有达到自动处理条件的低风险关系，才会直接保存为关系。这样可以避免模型一次判断就静默删除旧知识。

## 五、`review_tasks`：人工审批任务表

这张表是“需要人看一眼”的工作队列。UI 的人工审批页主要读取它。

### 字段说明

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `task_id` | `text` | 审批任务编号。 |
| `task_type` | `text` | 任务类型：`claim` 表示单条声明需要核验，`relation` 表示两条声明的关系需要判断。 |
| `claim_id` | `text` | 需要处理的新声明或主声明。 |
| `other_claim_id` | `text` | 关系任务中的另一条声明。单条声明任务为空。 |
| `proposed_relation` | `text` | 系统建议的关系，例如 `contradicts`、`duplicate` 或 `supersedes`。它是候选意见，不是最终结论。 |
| `effective_at` | `text` | 如果涉及替代关系，记录建议生效日期。 |
| `confidence` | `real` | 这项审批候选的模型置信度，范围 0 到 1。 |
| `reason` | `text` | 为什么进入人工审批，以及模型给出的理由。 |
| `status` | `text` | `pending` 待处理、`confirmed` 已确认、`dismissed` 已驳回或忽略。 |
| `resolution` | `text` | 人工处理结果或备注。 |
| `created_at` | `text` | 任务创建时间。 |
| `resolved_at` | `text` | 任务完成时间。未处理时为空。 |

### 人工审批后会发生什么

人工选择结果后，系统会更新关系、声明状态或文档维护标签。例如确认“B 已替代 A”后，A 可以变成 `superseded`，B 保持 `active`；确认某条声明不可信时，可以将它撤回或把文档标为待删除。

## 六、`claim_extractions`：声明抽取记录表

这是一张过程记录表，不是给业务人员直接维护的台账。它用于判断某个文档版本是否已经完成过抽取。

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `version_id` | `text` | 被抽取的文档版本。一个版本最多对应一条抽取记录。 |
| `claim_count` | `integer` | 该版本抽取出多少条声明。可以是 0。 |
| `extracted_at` | `text` | 抽取完成时间。 |

如果文件内容发生变化，系统会生成新的 `version_id`，因此新版本会重新抽取，不会错误地沿用旧版本的抽取结果。

## 七、`maintenance_runs`：扫描任务记录表

这张表用于记录 UI 中的进度条、扫描状态和最后一次扫描结果。

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `run_id` | `text` | 本次扫描任务编号。 |
| `run_type` | `text` | 扫描类型，例如 `full_scan` 全量、`incremental_scan` 增量、`batch_scan` 批量、`document_scan` 单篇。 |
| `status` | `text` | 当前状态，例如 `running` 扫描中、`finalizing` 收尾、`completed` 完成、`failed` 失败、`interrupted` 被中断。 |
| `total` | `integer` | 本次计划处理的文档总数。 |
| `completed` | `integer` | 已完成处理的文档数。 |
| `succeeded` | `integer` | 处理成功的文档数。 |
| `failed` | `integer` | 处理失败的文档数。 |
| `started_at` | `text` | 扫描开始时间。 |
| `updated_at` | `text` | 进度最近更新时间。 |
| `finished_at` | `text` | 扫描结束时间。扫描中为空。 |
| `error` | `text` | 任务级错误信息，例如服务重启导致任务中断。 |
| `summary_json` | `text` | 扫描完成后的汇总 JSON，例如新增、修改、未变化、失败数量。 |

进度百分比不是单独存储的，而是用 `completed / total` 计算出来的。

## 八、`screen_maintenance_backup_20261110`：维护备份表

这张表不是维护系统的主业务表。它保存某次 UI 维护操作前的文档状态，作用是出现误操作时方便追溯或恢复。

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `doc_id` | `text` | 备份时的文档编号。 |
| `metadata_json` | `text` | 备份时的文档维护元数据。 |
| `lifecycle` | `text` | 备份时的文档生命周期。 |
| `updated_at` | `text` | 备份时记录的更新时间。 |

表名带日期，说明它属于某次操作的快照。后续如果再生成备份，可能会出现新的同类备份表。清理备份前应先确认不再需要回滚。

## 表之间如何关联

```text
documents.doc_id
    ├── document_versions.doc_id
    └── claims.doc_id

document_versions.version_id
    ├── claims.version_id
    └── claim_extractions.version_id

claims.claim_id
    ├── claim_relations.source_claim_id
    ├── claim_relations.target_claim_id
    ├── review_tasks.claim_id
    └── review_tasks.other_claim_id
```

删除策略由这些关联决定：系统通常先把文档标记为 `deleted`，保留版本、声明和审核记录；满足 TTL 后才考虑物理清理。这样可以保留历史证据，避免误删后无法解释旧答案。

## 日常最常用的查询

以下命令只读数据库，不会修改数据。连接串建议通过环境变量传入：

```bash
export RAG_DATABASE_URL='postgresql://用户名:密码@主机:5432/数据库名'
```

### 查看所有表和数量

```bash
psql "$RAG_DATABASE_URL" -c "
SELECT table_name
FROM information_schema.tables
WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
ORDER BY table_name;"
```

```bash
psql "$RAG_DATABASE_URL" -c "
SELECT 'documents' AS table_name, count(*) FROM documents
UNION ALL SELECT 'document_versions', count(*) FROM document_versions
UNION ALL SELECT 'claims', count(*) FROM claims
UNION ALL SELECT 'claim_relations', count(*) FROM claim_relations
UNION ALL SELECT 'review_tasks', count(*) FROM review_tasks
UNION ALL SELECT 'claim_extractions', count(*) FROM claim_extractions
UNION ALL SELECT 'maintenance_runs', count(*) FROM maintenance_runs;"
```

### 查看需要人工审批的任务

```bash
psql "$RAG_DATABASE_URL" -c "
SELECT task_id, task_type, proposed_relation, confidence,
       status, reason, created_at
FROM review_tasks
WHERE status = 'pending'
ORDER BY created_at DESC;"
```

### 查看某篇文章的版本

```bash
psql "$RAG_DATABASE_URL" -c "
SELECT d.name, d.version AS current_version,
       v.version, v.version_id, v.content_hash, v.created_at
FROM documents d
JOIN document_versions v ON v.doc_id = d.doc_id
WHERE d.relative_path = '替换成文件相对路径'
ORDER BY v.version;"
```

### 查看当前有效声明

```bash
psql "$RAG_DATABASE_URL" -c "
SELECT subject, predicate, object, market, platform,
       valid_from, valid_to, lifecycle_status,
       verification_status, extraction_confidence
FROM claims
WHERE lifecycle_status = 'active'
ORDER BY extracted_at DESC
LIMIT 50;"
```

## 哪些字段不要手动乱改

以下字段由程序维护，直接修改可能造成版本、关系或扫描状态不一致：

- `doc_id`、`version_id`、`claim_id`；
- `content_hash`、`version`、`content`；
- `comparison_key`；
- `claim_extractions` 中的记录；
- `maintenance_runs` 中正在运行的任务；
- 关系两端的 `source_claim_id` 和 `target_claim_id`。

人工处理建议通过 UI 的“人工审批”、文档编辑、扫描和版本回滚功能完成。数据库直接修改适合数据修复和运维，修改前应先备份。

## 最后记住这四张核心表

如果只需要记住最重要的部分，可以记成：

1. `documents`：有哪些文章，现在是什么状态；
2. `document_versions`：文章每次修改后的原文快照；
3. `claims`：文章里有哪些可判断的事实；
4. `review_tasks`：哪些事实或关系需要人确认。

`claim_relations` 负责记录声明之间的关系，`claim_extractions` 和 `maintenance_runs` 负责记录系统过程，备份表负责留存某次维护前的状态。
