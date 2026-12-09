# Screen 知识库维护平台

Screen 是维护本地原始文档和 PostgreSQL 声明台账的独立 Web 服务。它不直接把中间表全部暴露给页面，只提供四个工作区：

- **总览**：文档数量、声明核验状态、待审批数量和文件分类饼图；
- **原始文档**：查看、新增、编辑、删除 `original_knowledge` 中的 Markdown/TXT 文件；
- **声明台账**：查看经过约束的主体、关系、结论、范围、有效期、状态和来源字段；
- **人工审批**：查看新旧原文证据，确认或驳回冲突、替代和低置信度任务。

列表接口默认使用 Redis 缓存 30 秒，缓存服务为 `rag-agent-redis`；Redis 临时不可用时自动读取 PostgreSQL，不影响功能。

## 启动

首次构建前端：

```bash
cd /home/kali/app/rag_agent/src/web
npm install
npm run build
```

启动 Redis 缓存容器（服务器已有 `redis:7-alpine` 镜像时无需下载）：

```bash
docker start rag-agent-redis 2>/dev/null || \
  docker run -d --name rag-agent-redis -p 6379:6379 \
  redis:7-alpine redis-server --appendonly yes
```

启动 Screen：

```bash
cd /home/kali/app/rag_agent
set -a
source .env
set +a
PYTHONPATH=src python -m web.screen \
  --root /home/kali/app/original_knowledge \
  --port 9664
```

浏览器访问：

```text
http://localhost:9664
```

安装项目后也可以使用项目入口命令：

```bash
screen-service --root /home/kali/app/original_knowledge --port 9664
```

## 使用 GNU Screen 后台运行

项目提供了一键管理脚本：

```bash
cd /home/kali/app/rag_agent
./script/screen.sh start
./script/screen.sh restart
./script/screen.sh stop
./script/screen.sh status
./script/screen.sh logs
```

脚本会使用固定会话名 `rag-agent-screen`，读取项目 `.env`，并通过健康检查确认服务状态。`logs` 会进入 Screen 会话；按 `Ctrl-A` 再按 `D` 可离开并保持服务运行。脚本只管理维护服务，不会停止 Redis。

文档列表和总览只读取台账，不会在页面请求期间遍历、哈希整个原始文件目录。直接在文件管理器里新增或修改文件后，点击“增量扫描”把变化同步进台账；这样翻页不会被目录扫描拖慢。

`screen -ls` 查看的是 GNU Screen 会话，不会列出普通 Python 进程。要让维护服务出现在 `screen -ls` 中，请使用：

```bash
screen -dmS rag-agent-screen /usr/bin/zsh -lc \
  'cd /home/kali/app/rag_agent && \
   set -a && source .env && set +a && \
   exec env PYTHONPATH=src python -m web.screen \
   --root /home/kali/app/original_knowledge --port 9664'
```

查看会话：

```bash
screen -ls
```

进入服务终端查看日志：

```bash
screen -r rag-agent-screen
```

退出会话但保持服务运行：按 `Ctrl-A`，再按 `D`。停止服务：

```bash
screen -S rag-agent-screen -X quit
```

数据库默认读取 `RAG_DATABASE_URL`，未配置时使用 `original_knowledge/.rag-agent-catalog.sqlite3`。服务只会把已约束的台账字段返回给浏览器，不返回 `claim_extractions`、`claim_relations` 等中间表的完整内容。

## 页面操作

新增或编辑原始文档后，点击右上角“增量扫描”。它会调用已配置的维护 Agent，抽取声明并生成关系判断。需要给全库补齐维护标签时，点击“全量扫描”；全量扫描会逐篇处理当前活跃文档，已处理版本也会重新参与标签汇总。火山对象存储和知识库权限还未接通时，页面仍会显示 `add_doc_v2` 或 `delete_doc` 计划，但不会伪造远端成功。

冲突、可能替代和低置信度任务会进入“人工审批”，同时在文档列表标记 `待人工审批`。打开任务可以看到新旧声明原文、来源文档、关系和置信度；处理后状态会同步回文档标签和声明台账。

文档列表的维护标签使用中文展示：`正常`、`待人工审批`、`冲突`、`已争议`、`待确认替代`、`已被替代`、`声明待核验`、`扫描失败`。筛选项来自同一套标签字典，不再出现列表标签和筛选项不一致。

维护 Agent 通过 `.env` 中的 `OPENAI_BASE_URL`、`OPENAI_API_KEY` 和 `OPENAI_MODEL` 连接中转站。GPT-5/GPT-6 模型默认使用官方 OpenAI Responses 流式格式，并声明 `Accept: text/event-stream`；这与中转站给出的 `wire_api = "responses"` 配置一致。如中转站只提供 Chat Completions，可增加 `OPENAI_WIRE_API=chat_completions`。

删除采用软删除：原文件、文档版本和声明历史会保留 30 天，列表中显示“已软删除”，可以恢复。版本按钮可以查看历史版本并回滚；“清理过期软删除”会执行 TTL 清理，默认 TTL 为 30 天，也可以通过 `SCREEN_SOFT_DELETE_TTL_DAYS` 配置。
