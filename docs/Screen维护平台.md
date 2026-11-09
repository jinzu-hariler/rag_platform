# Screen 知识库维护平台

Screen 是维护本地原始文档和 PostgreSQL 声明台账的独立 Web 服务。它不直接把中间表全部暴露给页面，只提供四个工作区：

- **总览**：文档数量、声明核验状态、待审批数量和文件分类饼图；
- **原始文档**：查看、新增、编辑、删除 `original_knowledge` 中的 Markdown/TXT 文件；
- **声明台账**：查看经过约束的主体、关系、结论、范围、有效期、状态和来源字段；
- **人工审批**：查看新旧原文证据，确认或驳回冲突、替代和低置信度任务。

## 启动

首次构建前端：

```bash
cd /home/kali/app/rag_agent/src/web
npm install
npm run build
```

启动 Screen：

```bash
cd /home/kali/app/rag_agent
set -a
source .env
set +a
PYTHONPATH=src python -m web.screen \
  --root /home/kali/app/original_knowledge \
  --port 9663
```

浏览器访问：

```text
http://localhost:9663
```

安装项目后也可以使用入口命令：

```bash
screen --root /home/kali/app/original_knowledge --port 9663
```

数据库默认读取 `RAG_DATABASE_URL`，未配置时使用 `original_knowledge/.rag-agent-catalog.sqlite3`。服务只会把已约束的台账字段返回给浏览器，不返回 `claim_extractions`、`claim_relations` 等中间表的完整内容。

## 页面操作

新增或编辑原始文档后，点击右上角“运行维护扫描”。它会调用已配置的维护 Agent，抽取声明并生成关系判断。火山对象存储和知识库权限还未接通时，页面仍会显示 `add_doc_v2` 或 `delete_doc` 计划，但不会伪造远端成功。

冲突、可能替代和低置信度任务会进入“人工审批”，同时在文档列表标记 `pending_review`。打开任务可以看到新旧声明原文、来源文档、关系和置信度；处理后状态会同步回文档标签和声明台账。
