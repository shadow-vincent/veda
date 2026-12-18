# Veda 架构

Veda 围绕一次可核对的项目交接组织数据。一次交接需要知道当前判断、判断的出处、要继续修改的文件版本，以及尚未解决的问题。浏览器给人查看与复核，MCP 让助手在下一次会话按任务取回相同的信息。

## 组件

| 组件 | 作用 | 代码入口 |
| --- | --- | --- |
| 启动与命令行 | 选择底账、启动 Web 和 MCP、生成客户端配置、迁移和诊断 | [veda.py](veda.py)、[veda_hosts.py](veda_hosts.py) |
| Web 核查窗与 REST | 展示项目记录、上传和检查原件、审阅采集与模型提议、发布交接 | [web/](web/)、[veda_app.py](veda_app.py) |
| MCP | 提供面向助手的项目发现、任务简报、资料读取及受版本约束的写入。支持本机 Streamable HTTP 与 stdio | [veda_mcp.py](veda_mcp.py)、[veda_tasks.py](veda_tasks.py) |
| 项目底账 | 保存判断及其修订、文件与指纹、请求回执、交接、证据和交付复核 | [veda_store.py](veda_store.py)、[veda_handoff.py](veda_handoff.py)、[veda_reviews.py](veda_reviews.py) |
| 便携与导出 | 管理库身份、SQLite 在线快照、整库迁移及单项目导出 | [veda_vault.py](veda_vault.py)、[veda_project_export.py](veda_project_export.py)、[veda_release.py](veda_release.py) |
| 采集与检索 | 收件箱、导入预览、重复内容识别和出处保留。基础检索用 SQLite FTS5，可结合本机向量索引 | [veda_capture.py](veda_capture.py)、[veda_memory.py](veda_memory.py)、[veda_embeddings.py](veda_embeddings.py) |
| 权限与可选模型 | 核验角色和项目范围，按明确配置运行分析任务，记录候选变更并等待复核 | [veda_auth.py](veda_auth.py)、[veda_core.py](veda_core.py)、[veda_jobs.py](veda_jobs.py)、[veda_providers.py](veda_providers.py) |

## 对话与上下文包

[对话解析](veda_conversation.py) 识别 Markdown 消息和出处，导入后由宿主提炼候选。人工确认时可通过[证据核查](veda_evidence.py)比对固定原件的引文和位置。[上下文包](veda_export.py)可供其他助手接手，返回内容先进入收件箱复核。

## 一次交接的读写

1. **固定证据。** 登记文件字节并生成资产 ID 和 SHA-256。判断引用具体资产及页、段落、幻灯片或单元格位置。相同文件内容可复用底层存储。
2. **记录判断。** 记录结论、项目适用范围、采用和确认状态。修订沿用记录 ID，关联的旧交付可进入待复核。写入按项目版本检查冲突，支持幂等的写入操作用请求编号追溯和安全重试。
3. **发布交接。** 先预览，再保存完成事项、已核查与待核查项，并选择具体续改稿和参考件。执行者用发布回执和停点 ID 核对结果。
4. **接手新任务。** 新会话定位项目，按本次任务请求简报。简报附带覆盖范围和相关停点，再按资产 ID 读取固定出处或完整原件。文件原件可通过 SHA-256 核对版本。

## 数据和访问边界

- `veda.sqlite3` 保存记录、版本历史和固定原件，`veda-vault.json` 标识便携库。整库迁移保留库 ID，单项目导出生成独立库 ID。两份副本都继续写入时，可用 `diff` 核对差异后人工处理。
- Web 和 HTTP MCP 默认监听本机回环。默认本机兼容模式信任无令牌的回环请求。需要按身份限制时，使用角色与项目范围令牌并启用强制鉴权。底账文件同时受操作系统账户权限约束。
- 模型分析与判断写入分属两个环节。项目默认关闭外部模型分析，标为 `confidential` 的材料仅允许本机模型处理。模型生成候选，由人或被授权的流程复核。通过 MCP 读取的资料由客户端独立处理。
