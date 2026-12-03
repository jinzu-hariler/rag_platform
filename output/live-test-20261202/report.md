# 两篇真实文档分流与入库测试

测试日期：2026-12-02。平台：本机 9663，TOS 桶：`wjz-rag`，火山知识库：`rag_test`（`kb-5a3637d12f870b82`）。

## 结果

| 样本 | 实际流程 | 结果 |
| --- | --- | --- |
| `(Q2 '26) Marie Claire UK - Voucher Media Deck.pdf` | 自动分流至媒体 → MinerU → DeepSeek → 公开信息补充 → 本地媒体库 → 原件 TOS → 媒体包 TOS | 成功，70 个抽取字段，15 条媒体点位；联网补充成功 |
| `广告行业标准与技术_程序化SChain验证提升供应路径可信度_26-09-15_17.md` | 自动分流至知识库 → 声明索引 → 单篇维护扫描 → 原件 TOS → 知识库发布 → 云端解析 → 真实检索 | 成功，7 条声明，维护正常，云端检索第一条命中本篇 |

媒体样本来自 `D:\notes_fosho\媒体信息`；知识库样本按用户后续指示改取 `D:\notes_fosho\知识库文档\新文档\original_knowledge\original_knowledge`。

## 可追踪标识

- 媒体 document_id：`doc_0ca6709da5b2fa87710efd2d123b04e0`
- 媒体 version_id：`version_42db9b45da740b80a81807e3c11fc22f`
- 媒体 media_id：`1776232632768425`
- 媒体原件 SHA-256：`9515ed7e7e61835c4f9d7fa88354011595b8b0fa1d3a950a4e6525582587148d`
- 知识库 document_id：`doc_8658514c92d3fc35be22c7efaada2c93`
- 知识库 version_id：`doc_8658514c92d3fc35be22c7efaada2c93:v1`
- 火山云端 doc_id：`rag_agent_9f6416ea51fe3333bb13d43bd3b6e18888f8c8d8`
- 知识库原件 SHA-256：`6ac989aecfebc51c6ad354876b0c84974e925158cdfca033d475617a1a23096a`
- 知识库发布任务：`kb_sync_aa1f969d1e81dd57cc30bf7c`，eligible=1、uploaded=1、registered=1、removed=0、failed=0。

## 实际核验

- 从平台下载 TOS 媒体原件、媒体交付包，与本地原件/包逐字节一致；包内包含原始 PDF、处理后原件.md、补充.json、说明.md，原始 PDF 哈希一致。
- 媒体 15 条点位已持久化，关联上述文档、版本和媒体 ID，并保留字段来源证据。
- 知识库本地正文、TOS 原件、知识库发布用 TOS Markdown 均与源 MD 逐字节一致。
- 声明索引覆盖 7/7 核心单元；本轮粗提取记录中 fallback_count=6，表示其中 6 项由原文回填机制补齐，不能将其解释为全部由模型成功结构化抽取。此测试验证流程连通，不代表抽取准确率评估。
- 单篇维护扫描完成，状态 normal、门禁 ready、待审批 0。未手工强制修改健康标签。
- 云端新文档 process_status=0；原有两篇云端文档仍在。云端总文档由 2 篇增至 3 篇。
- 检索问题 `SChain 验证 ads.txt sellers.json` 第一条返回新增文章，得分约 0.477。
- 浏览器实际检查「录入记录」：媒体显示粗提取成功/联网已搜索/交付包已上传；MD 显示维护正常/原件已上传/知识库已同步。
- 浏览器实际检查「知识库同步」：rag_test 已连接、3 篇云端文档、同步状态已同步，检索展开显示新增文章正文。
- 真实回读回归测试：`tests/integration/test_docflow_pipeline_live.py` 与 `test_knowledge_cloud_live.py`，共 4 项通过；没有使用 mock。
- 源文件未修改；原有失败记录未删除；其他用户导入的 IAB 文章未扫描或发布。

## 修复与格式边界

1. PDF 原失败原因是 MinerU 已完成解析，但结果 CDN 下载遇到代理 TLS EOF。新增独立下载模块，先用系统网络，失败后使用仍校验证书的直连；没有关闭 TLS 校验，没有把 MinerU API 凭证发送给 CDN。修复后从平台重新上传同一真实 PDF，完整流程成功。
2. 根据用户授权新增标准 DOCX → Markdown 的知识库入口，原始 Word 保留为单独原件；新增 markitdown 的 docx 依赖。MD/TXT 入口保持不变。
3. 老目录中的 54 个 `.docx` 扩展名文件均为 OLE 容器，选定旧样本可识别 WordDocument 流，不能当标准 DOCX ZIP 读取。增加明确转换提示，不再默认进入媒体解析。旧 DOC、扫描图片型 Word 不在本轮支持范围内。
4. 本轮未取得真正的标准 DOCX 样本，因此 Word 的正向入库未做验收；只对用户真实旧格式样本验证了分流和明确拒绝。不能将本次 PDF+MD 成功等同于 Word 已完成端到端实测。
5. 用户授权后已重启 9663 服务，健康接口正常；前端构建及 Python 编译检查通过。

本次新增的成功入库仅为上述两篇逻辑文档；保留结果供用户检查，不自动清理或删除。
