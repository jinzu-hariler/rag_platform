# 2026-12-07 Word 上传识别与自动转换验收

## 实施结果

平台按真实容器识别 DOC / DOCX，前端、上传校验和知识路由接收两种扩展名。
旧版 DOC 使用 LibreOffice 转为临时 DOCX，再通过现有 MarkItDown 生成 Markdown。
同一请求的预检和录入复用解析文本；上传 API、数据库结构、去重与发布门禁不变。
原始文件名、字节、原件哈希仍由现有资产链保存。未批量录入或发布源目录。

转换器位于 `src/web/word_conversion.py`，识别 OLE 内 WordDocument、表流及加密标志，
验证 DOCX 类型声明和正文 XML。缺少组件、密码保护、损坏和空正文均明确报错。
每次转换使用独立临时目录、独立配置、禁用宏的配置；同进程串行，120 秒超时并终止进程树。
图片型无正文文档提示先 OCR，不以图片 Markdown 冒充有效正文。

Windows 系统级 MSI 安装返回 1603，改为将经过 SHA-256 核验的官方 LibreOffice 26.8.3
安装包解压到 `%LOCALAPPDATA%\DocFlow\LibreOffice`，无需修改系统 Office 关联，应用自动发现该路径。
Python 环境增加 olefile；Dockerfile 增加 libreoffice-writer，Linux 容器需重新构建。

## 全目录真实解析

输入：`D:\notes_fosho\知识库文档\老文档\processed_doc\processed_doc`。
每份文件运行真实格式识别及 Markdown 提取，逐份比对解析前后源文件 SHA-256。

| 扩展名 | 实际格式 | 数量 | 正文提取成功 | 失败 |
| --- | --- | ---: | ---: | ---: |
| .doc | 旧版 DOC | 511 | 511 | 0 |
| .docx | 旧版 DOC | 54 | 54 | 0 |
| .doc | 真正 DOCX | 43 | 29 | 14 |
| 合计 | | 608 | 594 | 14 |

608 份源文件哈希全部保持一致。565 份旧版 DOC 全部通过，原先触发错误的 54 份误命名 DOCX 全部通过。
运行证据：`output/word-validation/corpus-full.jsonl`，日志 `corpus.stdout.log`。
报告支持中断续查；JSONL 可能保留同一路径的早期失败记录，统计按每个完整路径最后一条记录计算。
最后一轮完成剩余 573 份，耗时约 1235 秒；此前完成的 35 份通过源文件哈希核验后复用。

以下 14 份真正 DOCX 仍无法通过现有正文解析器，逐份复查的底层原因均为包内缺少
`word/../NULL` 引用部件。平台拒绝录入这些失败结果，没有静默生成空稿；这与旧版 DOC 扩展名不匹配不同。

1. 13 Best Practices to Level Up Your Affiliate Marketing Program + Tips for Affiliates to Boost Their Income.doc
2. 2023品牌出海推广如何玩转海外达人种草？.doc
3. 2023品牌怎么做联盟营销，这七个电商趋势你了解了吗？.doc
4. Affiliate Marketing Trends You Need to Know in 2023.doc
5. 如何合理设置联盟营销项目佣金比例？.doc
6. 实现营收增长 提升客户留存  做出海的你永远可以相信合作伙伴营销!.doc
7. 带你走出联盟营销6大误区 联盟营销指南系列 03.doc
8. 成也Deal，败也Deal，跨境电商Deal论坛推广那些事.doc
9. 独立站联盟营销特殊的追踪形式-Clickless Tracking.doc
10. 直播笔记 DTC独立站应该了解的海外网红合作要点.doc
11. 联盟客招募难？出海营销人员不如换个思路！.doc
12. 联盟营销CPS广告作弊八仙过海之作弊篇.doc
13. 联盟营销经理地位跃升，如何借助网红营销快速崛起？.doc
14. 黑五网一数据创新高，网红营销有何表现？.doc

复现命令（报告路径须新建，续查时加 `--resume`）：

```powershell
& '.venv-win/Scripts/python.exe' -u script/check-word-inputs.py `
  'D:/notes_fosho/知识库文档/老文档/processed_doc/processed_doc' `
  --report output/word-validation/new-run.jsonl --workers 4
```

## 接口、版本与异常回归

真实文件测试覆盖同步／异步上传、DOCX 正反向误命名、原件下载字节与哈希、重复版本复用、
显式新版本及历史原件、并发转换、真实转换进程超时后重试、组件缺失后重试、真实加密 DOCX、
截断损坏样本、空正文及将真实 XLSX 误命名为 DOCX。使用临时 SQLite，不替换解析器或云客户端。
默认无模型凭证用例仅验证格式处理及台账行为，字段抽取另行用真实模型验收。

- Word、文档身份、文件库和数据库资产组合回归：33 passed，3 skipped。
- 开启 `DOCFLOW_WORD_LIVE=1` 的真实上传＋模型字段抽取：1 passed；TOS 凭证置空，未发布云端。
- 在真实 Word 样本上追加中文表格及 2027 元金额的版本上传、正文与原件验证：1 passed。
- Vite 生产构建通过；git diff --check 通过，仅有既存 CRLF 提示。
- 跳过项为显式开启的外部服务测试；未验证 Linux Docker 实际构建与运行。

日志位于 `output/word-validation/` 的 `tests.*.log`、`live.*.log`、`table.*.log`。
测试所需真实加密样本通过 msoffcrypto-tool 对原 DOCX 加密生成；该工具仅用于本机验收，不是运行依赖。

## 本地启用与清理

确认正式台账无运行中上传、扫描后，重启本地 9663 服务，健康接口返回 ok，继续使用
`%LOCALAPPDATA%\DocFlow\platform.sqlite3`。新前端构建已经生成，浏览器刷新后生效。
没有修改源目录、历史资料、既有数据库内容或云端对象。

删除了被自动转换替代的“旧版 DOC 一律拒绝”分支及重复的 DOCX 转换实现，原有拒绝测试更新为真实转换断言。
Vite 按现有构建入口替换过期生成资源，没有删除业务源文件；用户原有未提交修改保留。
安装包、失败安装日志和验收证据保留在忽略的 output 目录，转换中间文件由 TemporaryDirectory 自动清理。
