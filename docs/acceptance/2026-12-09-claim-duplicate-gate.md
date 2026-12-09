# 声明重复关系误阻止整篇文档发布

## 问题与改动

两篇独立的中国平安中秋文章共享“中国平安为品牌、INFINITY GROUP 上海为代理商”等声明。维护关系将其中一些声明标记为 `duplicate`，状态汇总却把声明级关系提升成整篇文档 `duplicate`，并设置 `maintenance_gate=blocked`。这导致用户明确选为独立文件的文章无法进入知识库同步候选。

现将声明关系与文档健康分类分开：声明级 `duplicate` / `supersedes` 关系继续保留用于证据查看，不再自动给整篇文档加重复标签。整篇文档的重复阻断仍由正文确认为完全重复的 `article_duplicate_version` 等文档级判断负责。服务启动时会自动修复旧版缓存状态，同时跳过已确认的正文重复、扫描错误、尚未扫描和人工标注状态。

## 验收证据

| 检查 | 结果 |
| --- | --- |
| 真实用户数据库隔离副本上的完整启动修复、关系和原件回归 | `tests/integration/test_claim_duplicate_health_real.py`：6项通过 |
| 声明级重复关系不阻止独立文档 | 定向单测：1项通过 |
| Python 编译与 `git diff --check` | 通过 |
| 两篇实际文件的运行服务文件库状态 | 均为 `normal`、`maintenance_gate=ready`、`article_duplicate_version=null` |
| 两篇原件下载 | `/api/library/.../original` 均返回 HTTP 200（1284、1656字节） |
| 知识库候选集 | 两篇均出现在本地 `_eligible_documents()` 结果中；未在本验收中调用火山 API |
| 数据保全 | 正文与内容哈希、上传来源、声明、声明关系和审批行保持一致 |

修复版服务运行于 `http://127.0.0.1:9665`，进程 PID `33684`，连接本机平台数据库 `%LOCALAPPDATA%\DocFlow\platform.sqlite3`。此前 `9664` 实例仍在运行，未被停止；它不会加载本次修复。使用者应访问 `9665`，或由维护者后续在合适时机重启 `9664`。

没有真实云端同步或远端检索验收。平台通过门禁只表示具备同步资格，不表示火山云已收到或已可检索。
