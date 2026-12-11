# 用 Veda 接续项目

用户要求继续项目、找回依据或核查交付时，通过本工作区的本机 `veda` MCP 工具工作。

1. 开始时用 `veda_list_projects` 定位项目，再用 `veda_task_context` 带上本次任务和用途（`meeting`/`delivery`/`handoff`/`pending`，其中 `pending` 可列全全部待确认与待复核事项；可传 `as_of` 区分已生效与未来生效判断）。可复制 `brief` 交接，需查全项目时用 `veda_get_context`。项目归属有歧义时再询问用户。
2. 按任务包给出的资产 ID 和出处打开固定版本。核对来源时给出实际文件名与行号、段落、幻灯片页码、工作表单元格或表格位置，长文用 `veda_read_asset` 传 `query` 直接定位关键词或按需分页。
3. 工作中用 `veda_save_record` 登记新判断（含可选 `effective_from` 业务生效日），纠正时沿用记录 ID。写清材料来源、采用范围及确认状态。明确提炼成通用方法后才用 `veda_save_method` 登记，跨项目带入后按目标项目重新核对。用户显式选择实验性 Core 并提供可用材料时，可用 `veda_propose_update` 与 `veda_manage_proposal`（受项目外发策略约束，不会绕过审核直接确认口径）。
4. 项目结论只改变一项时，沿用判断 ID 并更新相应 `scope_decisions`。用 `veda_delivery_reviews` 查看受影响的交付，实际核对固定版本及位置后才用 `veda_save_delivery_review` 登记结果和证据。
5. 收尾时用 `veda_preview_handoff` 核对变更，`veda_save_handoff` 交回实际交付、已核查、待核查和下一步。用资产 ID 区分下次续改和参考。写入使用读取到的项目版本，重试沿用原请求编号。用 `veda_get_handoff` 核查进度，收到 published 回执和停点 ID 后报告。人需要可读稿时用 `veda_export_handoff`。

核查窗与这些工具共用同一份本机底账。若工具不可用，说明当前接入状态；工作目录里的可变文件只代表工作副本。

搬迁后从目标资料夹接入，按 README 将各助手的全局 HTTP 配置指向本机服务。先用 `veda_vault_info` 核对库 ID、位置标识和可用操作，再继续写入。
