# RAG Agent 本地知识维护器

这个项目提供文档录入、版本管理、事实声明维护和发布。Screen 和 DocFlow 使用同一个数据库，保存原件字节、正文、结果包、处理进度、审核和发布记录。火山 TOS 可保存用于交付和知识库发布的副本。启用同步后，通过健康门禁的版本会注册到火山知识库，由云端解析、建立索引并提供检索。

## 已实现

- 根据相对路径生成稳定 `doc_id`，用 SHA-256 检测文档变化。
- 保存不可变文档版本快照；更新当前文件不会覆盖历史版本正文。
- 为文档版本抽取声明，并保存原文引句、切片 ID、适用范围、有效时间、来源权威等级和抽取置信度。
- 为相似声明生成关系候选；重复、支持、补充关系达到阈值后自动记账，冲突和非明确替代关系进入人工审核；只有明确替代、生效日期和高置信度同时满足时才自动更新旧状态。
- 审核确认冲突后将双方声明标为 `contested`；确认替代后将旧声明标为 `superseded`。
- 本地查询支持当前/历史/比较/冲突意图、有效时间、市场/平台/目标过滤、来源权威排序和软时间衰减。
- 时间衰减锚点独立记录来源：优先使用文档明确的观察/发布时间，其次识别文件名中的 `YY-MM-DD`，再使用文件修改日期；该锚点不改变声明有效期。
- 明确过期日期可通过 `expire` 转成 `historical`。旧声明和旧文档版本会保留。
- `.env`、SQLite 数据库和运行缓存均被 Git 忽略。
- 支持 SQLite 与 PostgreSQL；SQLite 保留为本地测试后端，PostgreSQL DSN 只从环境变量或 `--db` 参数读取。
- 提供 `migrate-sqlite`，仅向空 PostgreSQL 数据库复制台账，目标已有记录时停止。

## 准备

安装项目：

```bash
python -m pip install -e .
```

Word 上传支持 `.doc` 和 `.docx`，按文件真实内容识别格式，即使扩展名写反也可解析。
旧版 DOC 使用 LibreOffice 无界面转换，再沿用 DOCX → Markdown 流程；原始文件名、字节和哈希保持不变。
Windows 服务需安装 LibreOffice（`winget install --id TheDocumentFoundation.LibreOffice --exact --source winget`），
Linux 可安装 `libreoffice-writer`；项目 Docker 镜像已包含该依赖，更新后需重新构建镜像。
默认查找 PATH 和 Windows 标准安装目录，非标准安装位置可在 `.env` 设置 `SOFFICE_CMD` 为 soffice 可执行文件路径。
无管理员权限的 Windows 环境也可将官方安装包解压至 `%LOCALAPPDATA%\DocFlow\LibreOffice`，服务会自动识别该目录。
转换按进程串行，每份文件使用独立临时目录，120 秒超时；加密、损坏和空正文会明确报错，不进入后续录入与发布。

环境变量使用 `.env` 文件，变量名参考 [.env.example](.env.example)：

```text
OPENAI_BASE_URL=...
OPENAI_API_KEY=...
OPENAI_MODEL=...
RAG_DATABASE_URL=postgresql://postgres:<password>@192.168.100.10:5432/postgres
```

命令支持 `--env-file` 指定配置文件；进程中已经设置的环境变量优先于文件值。
`RAG_DATABASE_URL` 可填写 SQLite 绝对路径或专用于本平台的 PostgreSQL URL。未配置时默认使用 `%LOCALAPPDATA%\DocFlow\platform.sqlite3`（Windows）或 `~/.local/share/DocFlow/platform.sqlite3`（Linux）。Windows 的 `script/start-local.ps1` 启动本机 SQLite 实例。

## 操作示例

`--root` 只指定显式导入的来源目录。使用 `--db` 可覆盖数据库位置，扫描和日常编辑直接使用数据库。

迁移一份旧版 SQLite 知识维护台账到空 PostgreSQL 数据库。此命令覆盖旧文档、版本和声明等表，完整平台数据库和二进制资产需单独迁移。

```bash
rag-agent --root /home/kali/app/original_knowledge migrate-sqlite --source /path/to/catalog.sqlite3
```

迁移命令保留 SQLite 源文件。若目标表已有任意记录，命令会中止，不会覆盖或合并数据。

需要导入目录时先执行 `import-directory`，后续扫描检查已入库的文档。模型连接可用 `llm-test` 核对。

```bash
rag-agent --root /home/kali/app/original_knowledge import-directory
rag-agent --root /home/kali/app/original_knowledge scan
rag-agent --root /home/kali/app/original_knowledge llm-test
```

为一篇文章抽取声明并查看结果：

```bash
rag-agent --root /home/kali/app/original_knowledge claims extract doc_<id>
rag-agent --root /home/kali/app/original_knowledge claims list --doc-id doc_<id>
```

## 直观验收：新增文章 X

现在可以直接运行 `process` 验收“本地新增文件 → 维护判断 → 火山操作边界”。当前默认是计划模式，不发送网络请求，但输出会明确给出后续的 `add_doc_v2` 或 `delete_doc` 操作、文档标签和审核任务。

```bash
rag-agent --root /home/kali/app/original_knowledge \
  --db "$RAG_DATABASE_URL" process
```

在 `original_knowledge` 新增一篇文章 X 后再次运行：

- 没有相似冲突时，文档会标为 `new`，`maintenance_gate` 为 `ready`，并输出 `action=add_or_replace`、`operation=add_doc_v2`、`doc_id`、Markdown 类型和待上传的 TOS URI。这证明流程已经到达火山知识库边界。
- 发现同范围矛盾时，文档仍会输出 `add_or_replace` 计划，同时标为 `conflict`、`pending_review`，并在 `pending_reviews` 中展示新旧声明、原文引句和 `proposed_relation=contradicts`。这证明文章没有被静默丢弃，后续可按标签筛选人工审批。
- 发现可能替代但无法自动确认时，标签为 `supersession_candidate`、`pending_review`，不会自动下线旧文章。

处理后可以直接筛选需要人工审批的文档：

```bash
rag-agent --root /home/kali/app/original_knowledge \
  --db "$RAG_DATABASE_URL" list --label pending_review
```

输出中的 `knowledge_base_request_sent=false` 是当前权限未开通时的诚实状态；模型 API 仍可能已经被调用。拿到对象存储参数和火山权限后，只需替换知识库网关，前面的扫描、抽取、冲突判断和标签逻辑不变。

先小批量验收多篇文章（每篇可能产生模型 API 调用）：

```bash
rag-agent --root /home/kali/app/original_knowledge claims extract-all --limit 5
```

查看候选冲突并人工确认：

```bash
rag-agent --root /home/kali/app/original_knowledge review enqueue claim_<id> --reason "验收抽取结果"
rag-agent --root /home/kali/app/original_knowledge review list
rag-agent --root /home/kali/app/original_knowledge review decide review_<id> --decision verify
```

声明审核支持：

- `verify`：确认抽取出的声明有来源依据；
- `reject`：确认这条声明不应保留，将其标为撤回；
- `confirm`：确认冲突或替代关系；
- `dismiss`：驳回关系候选。

查询当前有效声明、历史事实或冲突：

```bash
rag-agent --root /home/kali/app/original_knowledge claims query "媒介投放趋势怎么变化"
rag-agent --root /home/kali/app/original_knowledge claims query "媒介投放趋势" --intent historical --as-of 2024-06-01
rag-agent --root /home/kali/app/original_knowledge claims query "媒介投放趋势" --intent conflict --market 中国
```

处理已过期声明：

```bash
rag-agent --root /home/kali/app/original_knowledge expire
```

所有命令也可以使用模块形式运行：

```bash
PYTHONPATH=src python -m rag_agent --root /home/kali/app/original_knowledge claims list
```

## 当前边界

- 模型置信度只表示抽取或关系判断把握，不等于事实真实度。
- `claims extract` 对同一文档版本只处理一次；文档内容变化后会生成新版本并重新抽取。
- 只有来源原文包含的精确引句才会保存，模型补不出的时间和范围保持为空。
- 当前相似候选使用本地词项重叠生成，再让模型分类；候选召回率和误报率需要用真实文章验收后调节。
- `claims query` 是声明台账的本地检索验收接口，不代表 SearchKnowledge 已接入。火山调用和线上召回过滤留待公司权限开通后联调。
- 当前使用 PostgreSQL 或 SQLite 保存版本快照和声明台账；Neo4j 尚未接入。数据表为 `documents`、`document_versions`、`claims`、`claim_extractions`、`claim_relations`、`review_tasks`。

## 火山方舟接口依据

人工验收步骤见 [维护系统验收手册](docs/维护系统验收手册.md)，一键确定性演示命令为 `acceptance-demo`。

独立维护平台的启动和页面说明见 [Screen 知识库维护平台](docs/Screen维护平台.md)，本地默认服务端口为 `9664`。

后续知识库连接会沿用官方 Viking 文档接口：

- [add_doc_v2](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/add-doc-v2-1.md)：以 `doc_id`、`uri` 导入文档；Markdown 类型为 `markdown`。
- [文档增删改查接口](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/list-docs-2.md)：文档盘点、状态查询和删除。
- [导入文档](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/importing-a-document.md)：说明 TOS 目录导入是一次性扫描。

## 文枢媒体分流

Screen 页面新增“文枢分流”入口，可上传任意支持的文件并查看路由目标、粗提取字段、联网补充字段及来源、处理状态和稀疏媒体 JSON。没有可匹配媒体时会创建媒体记录；可选填写新的媒体 ID。联网补充只采用实际访问且标题或正文能确认媒体身份的网页证据，无法核实的字段不会显示，JSON 中保留 `null`。Excel 只用于开发期校验，不展示旧表对照结果。

自动路由默认把 Markdown 交给知识库；同时出现媒体信号时会双路由。其他常见文件在没有知识库信号时默认进入媒体服务。上传页面会显示传输和处理阶段，“录入记录”页可展开查看字段证据、JSON、服务目标和归档。

DocFlow 将每次录入和版本对应的原件、处理稿及包含 `说明.md`、`补充.json` 的 tar.gz 包写入数据库。从录入记录下载时按文档和版本读取。解析及打包使用系统临时目录，任务退出时清理。页面的「文档发布记录」用于追踪各版本的 TOS 上传和火山知识库登记结果。

「文件库」（`?view=library`）是独立于 TOS 浏览器的业务文件入口：按媒体文档、知识库原文分类，以文件名浏览，提供原件／正文下载、版本切换、正文差异、追加版本和恢复为新版本。详情展示每版原件区（大桶）和发布区（小桶）的实际关联；没有云端副本时明确显示未登记。最新录入不等于已发布，页面的发布记录不替代云端实时检查。文件库沿用平台的访问范围，不自动开放公网或匿名分享。

录入时相同内容（包括改名上传）复用已有版本并记录上传来源，不追加版本、不重置健康结论。不同文件名的修订稿根据正文、标题和原文链接提示候选，展示差异，由用户确认作为指定文档的新版本或独立文档；确认版本关系后仍须通过健康检查。旧重复历史保留编号与发布引用，并显示重复标记。真实文件、模型和浏览器验收结果见 [文档身份与重复版本修复](docs/acceptance/2026-12-03-document-identity.md)。

文件库的「删除」将整份逻辑文件及有效历史版本软删除，回收站可恢复，不增加版本；知识原文默认保留 30 天、媒体保留 15 天，恢复后仍需检查。删除不立即移除 TOS 对象，知识索引由后续同步撤回。详见 [删除与恢复验收](docs/acceptance/2026-12-04-file-library-delete.md)。

PDF 文本解析使用 `markitdown[pdf]`；扫描页通过 Poppler 转图，再由 Tesseract OCR 识别。系统需安装 `tesseract-ocr`、`tesseract-ocr-eng`、`tesseract-ocr-chi-sim` 和 `poppler-utils`。OCR 命令及语言可通过 `TESSERACT_CMD`、`DOCFLOW_TESSERACT_LANGS` 配置。

```bash
screen-service --port 9664
```

也可以在命令行指定现有文件：

```bash
docflow /path/to/media-kit.pdf
```

## Screen 演示与开发服务

Docker 演示端 9663 运行带版本标签的镜像。开发端 8663 挂载 `src/` 并启用热重载，使用独立的 SQLite 和 `docflow-dev` TOS 前缀。演示端 SQLite 文件可通过 `SCREEN_CATALOG_DB` 指向 `/var/lib/docflow/` 下的挂载目录，使用 PostgreSQL 时配置 `RAG_DATABASE_URL`。两个容器的出站代理可用 `SCREEN_PROXY` 和 `SCREEN_NO_PROXY` 配置。

启动开发服务：

```bash
./script/start-screen-dev.sh
```

Python 源码通过挂载目录自动重载。启动开发端不重建镜像；只有依赖或 Dockerfile 改动时才运行 `./script/build-screen-dev.sh`，构建流量默认走 `127.0.0.1:10808` 并重启开发容器。代理地址可通过 `SCREEN_BUILD_PROXY` 覆盖。在同一个工作目录中按以下顺序开发和发布，每次发布后再从 `main` 创建下一个开发分支。合并前先在开发分支提交已验收的改动：

```bash
git switch dev/v1
./script/start-screen-dev.sh
# 在 8663 开发并完成验收
git switch main
git merge --no-ff dev/v1
./script/deploy-screen-release.sh v1.1
git switch -c dev/v2
```

仓库已有 `v1.0` 标签和演示镜像，因此当前 `dev/v1` 验收后使用下一个未占用版本号（示例为 `v1.1`）。后续版本沿用相同流程：验收 `dev/v2`，合并到 `main`，发布 `v2.0`，再创建 `dev/v3`。发布脚本只接受 `main` 上干净且已提交的 Docker 构建输入，为镜像记录 Git commit；只有 9663 健康检查通过后才写入 Git tag 和本机 `.env`。若新容器未通过检查，脚本会自动重建并检查之前运行的镜像。已发布镜像也可手动回滚，例如恢复 v1.0：

```bash
sed -i 's/^SCREEN_DEMO_IMAGE=.*/SCREEN_DEMO_IMAGE=rag-agent-screen:v1.0/' .env
SCREEN_DEMO_IMAGE=rag-agent-screen:v1.0 docker compose --env-file .env \
  -f deploy/screen-compose.yaml -p rag-agent-screen \
  up -d --no-build --force-recreate screen-demo
```
