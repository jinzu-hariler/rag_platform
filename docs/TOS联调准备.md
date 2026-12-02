# TOS 联调准备

这次联调只需要准备一次测试文件，不需要把真实密钥提交到代码仓库或聊天窗口。推荐使用北京区域的私有 TOS 桶，项目和知识库仍使用 `FS_RAG`。

## 需要提供给开发环境的参数

| 参数 | 用途 | 备注 |
| --- | --- | --- |
| TOS region | 上传对象所在地域 | 使用 `cn-beijing`，知识库的 TOS 导入文档要求华北区域 |
| TOS endpoint | TOS SDK 访问地址 | `tos-cn-beijing.volces.com` |
| TOS bucket | 保存原始 Markdown | 由上级创建或授权，不需要把桶设为公共读 |
| TOS prefix | 文件目录前缀 | 例如 `rag-agent/`，建议单独目录 |
| TOS AK/SK | 本地脚本上传 TOS | 建议使用子账号；不要发到聊天中，只写入本地环境变量 |
| Viking API Key | 调用知识库文档接口 | 用于 `add_doc_v2`、`get_doc`、`list_docs`、`delete_doc` |
| 知识库定位 | 确认目标库 | `project=FS_RAG`、`collection=FS_RAG`；若平台返回 `resource_id`，一并记录 |
| TOS/Viking 授权状态 | 允许知识库读取 TOS | 在知识库控制台完成 TOS 授权或确认 `tos://` URI 可读 |

不需要提供：本地文件绝对路径、数据库密码、生产环境密钥。文件路径只在运行维护器的机器上使用。

## 推荐权限

给 TOS 子账号的权限只覆盖测试桶的测试前缀：

- `tos:Put*`：上传和覆盖文件；
- `tos:Get*`、`tos:Head*`：检查文件；
- `tos:ListBucket`：列出测试前缀；
- `tos:Delete*`：只有确实需要由程序删除 TOS 文件时才加；
- 不给 `tos:CreateBucket`，桶由管理员在控制台创建。

知识库账号需要能操作 `FS_RAG` 下的文档增删查。联调阶段可以使用官方全读写策略验证链路，稳定后再换成只允许目标知识库的自定义策略。

## 最简单的实操流程

### 1. 创建或确认 TOS 桶

在 TOS 控制台创建私有桶：

1. 选择区域 `华北2（北京）`；
2. 记录桶名；
3. 保持“私有”；
4. 建议打开版本控制，便于误覆盖后恢复；
5. 使用一个独立前缀，例如 `rag-agent/`。

官方文档：[创建存储桶](https://docs.volcengine.com/docs/zh/torch-object-storage/creating-buckets.md)

### 2. 创建子账号并授权

在 IAM 创建一个开启“编程访问”的子账号，生成 TOS AK/SK。把权限限制到上面的 bucket/prefix。

官方文档：[TOS 访问控制 IAM 策略](https://docs.volcengine.com/docs/zh/torch-object-storage/access-control-iam-policy.md)

AK/SK 获取和 Viking API 调用前置条件见：[VikingDB API 前置准备](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/preparation-in-advance.md)

### 3. 安装 SDK

在执行联调的 Python 环境安装：

```bash
python -m pip install tos
```

这里只安装 TOS 上传所需的 SDK。Viking 的 `vikingdb` Python 示例以官方文档当前提供的 SDK 为准；本项目暂不把它加入依赖，也不会在这一步发起知识库请求。若改用 AK/SK 签名方式调用 Viking API，官方前置文档使用 `python -m pip install volcengine`。

TOS Python SDK 的官方入口：[Python SDK 简介](https://docs.volcengine.com/docs/zh/torch-object-storage/introduction-to-python-sdk.md)

### 4. 上传一篇测试文件

先设置环境变量。不要把真实值写进 `.py` 文件：

```bash
export TOS_ACCESS_KEY='你的 TOS AK'
export TOS_SECRET_KEY='你的 TOS SK'
export TOS_BUCKET='你的 bucket 名'
export TOS_PREFIX='rag-agent'
export VIKING_API_KEY='你的 Viking API Key'
```

使用 TOS SDK 上传：

```python
import os
import tos

client = tos.TosClientV2(
    os.environ["TOS_ACCESS_KEY"],
    os.environ["TOS_SECRET_KEY"],
    "tos-cn-beijing.volces.com",
    "cn-beijing",
)
client.put_object_from_file(
    os.environ["TOS_BUCKET"],
    os.environ.get("TOS_PREFIX", "rag-agent").strip("/") + "/smoke.md",
    "/tmp/smoke.md",
)
```

普通上传适合小文件；TOS Python SDK 也提供分片和断点续传。官方说明：[上传对象概述](https://docs.volcengine.com/docs/zh/torch-object-storage/upload-object-overview-python-sdk.md)

### 5. 导入 FS_RAG

知识库导入请求使用固定的 `doc_id`。后续文件内容变化时继续使用这个 ID，就会覆盖原文档和切片：

```python
import os
from vikingdb.knowledge import VikingKnowledge
from vikingdb.auth import APIKey
from vikingdb.knowledge.models.doc import AddDocV2Request

client = VikingKnowledge(
    host="api-knowledgebase.mlp.cn-beijing.volces.com",
    region="cn-beijing",
    auth=APIKey(api_key=os.environ["VIKING_API_KEY"]),
    scheme="https",
)
collection = client.collection(collection_name="FS_RAG", project_name="FS_RAG")
collection.add_doc_v2(AddDocV2Request(
    doc_id="rag_agent_smoke_001",
    doc_name="smoke.md",
    doc_type="markdown",
    uri=f"tos://{os.environ['TOS_BUCKET']}/{os.environ.get('TOS_PREFIX', 'rag-agent').strip('/')}/smoke.md",
))
```

官方文档：[add_doc_v2](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/add-doc-v2-1.md)

### 6. 查询处理状态

用 `get_doc` 查询 `rag_agent_smoke_001`，等待 `process_status=0`（成功）后再测试检索。处理状态不是 0 时先查看 `failed_code` 和 `failed_msg`。

官方文档：[get_doc](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/get-doc-2.md)

### 7. 验证更新和删除

- 修改本地 `smoke.md`，重新上传同一 TOS key；
- 再次调用 `add_doc_v2`，仍使用 `rag_agent_smoke_001`；
- `get_doc` 确认处理成功；
- 最后调用 `delete_doc` 删除测试文档。

官方文档：[list_docs](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/list-docs-2.md)、[delete_doc](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/delete-doc-2.md)

知识库导入/删除后的检索索引可能有最多约 5 秒延迟。完整导入规则见：[导入文档](https://docs.volcengine.com/docs/zh/vector-database-vikingdb/importing-a-document.md)

## 当前代码边界

本项目当前只测试本地文件方法和火山操作计划，不会真的上传 TOS 或调用知识库。权限拿到后再实现 `KnowledgeBaseGateway`，联调参数通过环境变量注入。
