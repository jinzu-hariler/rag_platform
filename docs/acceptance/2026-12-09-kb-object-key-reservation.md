# 知识库同步对象键唯一约束修复验收

日期：2026-12-09。

## 问题与证据

运行库 `%LOCALAPPDATA%/DocFlow/platform.sqlite3` 的最近两次同步任务报错
`UNIQUE constraint failed: docflow_kb_sync_version_objects.object_key`，在上传前中断。

实际冲突文件为 `中文品牌案例_中国平安中秋《同一片月光》项目_26-10-13_43.md`：

- 当前文档：`doc_7545fe6cbd7941cbabfa7ef9846f10bf`。
- 已删除历史文档：`doc_dbb9c7b4eb814280bf803b4f0c186c0a`。
- 两者按可读文件名生成同一 `docflow-kb-small/文件名/v1/文件名.md` 对象键。

旧记录的状态已为 `deleted`，仍保留对象键及历史身份。原同步代码在调用 TOS 避让分配器之前就写台账，直接违反唯一约束；仅检查 TOS 是否存在也不能识别已清理对象留下的历史占用。

## 改动

1. 对候选路径先核对 TOS 对象归属，再以真实数据库唯一约束原子预留路径。
2. 路径属于其他历史版本时返回占用结果，使用已有的稳定文档短后缀继续分配；保留历史记录及唯一约束。
3. 预留成功后才上传。后续重试读取已登记键，不重复创建路径。
4. 路径分配失败记录为单篇失败及任务原因，继续处理其他文档，不对未取得的路径写失败记录。
5. 删除知识同步中已无调用的 `_object_key` 包装函数；共享命名函数仍被媒体流程使用，保留原有兼容参数。

## 验收

使用运行库的只读 SQLite backup 副本及真实已上传文章。未修改正式运行库的发布历史或原件。

| 用例 | 实测结果 |
| --- | --- |
| 真台账旧逻辑重现 | 直接 upsert 重现同一 object_key 唯一约束错误 |
| 已删除历史占用 | 原子预留返回占用；稳定后缀预留成功，旧记录所有字段不变 |
| 重启后重试 | 重新打开 SQLite 后复用同一路径及文档身份 |
| 8 个并发请求 | 真实 SQLite 中仅一个请求取得同一路径，另 7 个返回占用，无覆盖 |
| 真实 TOS 与火山知识库 | 随机测试前缀中，原路径在 TOS 返回 404、台账仍被历史占用；新文件成功避让，上传并解析成功 |
| 真实重复同步 | 再次同步 unchanged=1、uploaded=0、failed=0；TOS 下载内容等于真实文章正文 |
| 范围清理 | 仅删除本次随机前缀对象及确定性测试知识库文档 ID；正式对象未清理 |

执行命令：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/integration/test_kb_key_reservation_real.py tests/test_knowledge_sync.py -q
$env:KB_SYNC_WRITE_ACCEPTANCE='1'
.\.venv\Scripts\python.exe -m pytest tests/integration/test_kb_key_reservation_real.py::test_real_sync_deleted_path_collision_and_retry -q -s
```

第一条结果：16 通过、1 跳过（需显式开启真实云端写入）；第二条真实云端用例 1 通过。

相邻回归（对象键、事实重复健康修复、phase2 本地、知识同步）结果：26 通过、1 跳过、1 失败。
失败为既有跨进程文件身份用例 `test_real_file_identity_is_unique_across_processes`：
Windows 多进程队列在读取任务前出现 WinError 5/6 与 BrokenProcessPool，单独复测相同。
该失败尚未解决，不计为对象键功能验收通过。本次没有扩大到修改上传身份模块。

修改模块 compileall 与 git diff --check 通过。TOS SDK 有既有弃用警告。

## 启用边界

已停止并重新启动本任务管理的 9665 后端，修复版进程 PID 30600；知识同步和文件列表 HTTP 接口均返回 200。9664 原有实例尚未重启。
正式同步仍由用户点击触发；本次云端联调使用隔离测试身份和随机前缀，没有替用户批量发布正式文章。
本次不需要删除台账、清空数据库或改动 .env。PostgreSQL 的唯一冲突兼容路径已实现，本次只实测 SQLite。
