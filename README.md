# RAG Agent 本地文档维护器

这个目录先实现 `original_knowledge` 的本地增删改查和同步台账。当前不调用 TOS 或火山 API；TOS 访问权限获批后，再实现 `KnowledgeBaseGateway`，不改变本地目录和 SQLite 台账的行为。

## 现在已经实现的内容

- SQLite 持久化文档台账，默认放在源目录的 `.rag-agent-catalog.sqlite3`；也可以用 `--db` 指定到源目录之外。
- `doc_id` 根据相对路径生成稳定的 `doc_<sha256>`，满足火山文档 ID 的字符和长度要求。
- 内容 SHA-256 和版本号；内容没有变化时重复扫描不会产生更新。
- 新增、修改、读取、显式删除；文件写入使用同目录临时文件加 `os.replace`。
- `reconcile` 能发现新增、修改和缺失文件。缺失只标记为 `missing`，不会自动删除远端文档。
- TOS/知识库适配器是明确的占位接口，默认调用会抛出 `TosNotConfigured`，不会产生网络副作用。

## 使用示例

```bash
PYTHONPATH=src python -m rag_agent --root /home/kali/app/original_knowledge scan
PYTHONPATH=src python -m rag_agent --root /home/kali/app/original_knowledge list --lifecycle active
PYTHONPATH=src python -m rag_agent --root /home/kali/app/original_knowledge get doc_<sha256>
PYTHONPATH=src python -m rag_agent --root /home/kali/app/original_knowledge read doc_<sha256>
```

写入本地文件：

```bash
PYTHONPATH=src python -m rag_agent --root /home/kali/app/original_knowledge \
  add new_article.md --content-file /tmp/new_article.md
PYTHONPATH=src python -m rag_agent --root /home/kali/app/original_knowledge \
  update doc_<sha256> --content-file /tmp/revised_article.md
PYTHONPATH=src python -m rag_agent --root /home/kali/app/original_knowledge \
  delete doc_<sha256>
```

`scan` 只更新本地台账，不上传知识库。后续同步器应使用 `ReconcileReport.changed` 作为上传候选，并在火山处理状态成功后记录远端状态。

## 官方接口依据

已核对火山 Viking 知识库官方文档：

- [add_doc_v2](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/add-doc-v2-1.md)：以 `doc_id`、`uri` 导入文档；Markdown 类型为 `markdown`。
- [add 文档 API](https://docs.volcengine.com/docs/84313/1254624?lang=zh)：旧版 HTTP API 的 TOS/URL 导入方式；同一 `doc_id` 上传会覆盖旧文档。
- [list_docs](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/list-docs-2.md)、[get_doc](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/get-doc-2.md)、[delete_doc](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/delete-doc-2.md)：分别用于盘点、状态查询和删除。
- [导入文档](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/importing-a-document.md)：说明 TOS 目录导入是一次性扫描，内容更新需要用相同 `doc_id` 再次上传；当前 API/SDK 本地文件流程需先放到 TOS 或提供可访问 URL。

项目和知识库默认配置为 `FS_RAG`。TOS bucket、prefix、AK/SK 和实际 SDK 调用留在 `src/rag_agent/volcengine.py` 的占位配置中。
