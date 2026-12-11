# 用 Veda 接续本机项目

通过 Grok Bot 的 `local-exec` 在运行 Veda 的电脑上执行。先将以下命令中的程序路径固定为实际安装位置。在执行器的受保护环境中设置 `VEDA_GROK_TOKEN`，用 `veda.py token create --actor-id grok-bot --actor-type agent --role write --project PROJECT_ID` 签发单项目令牌。把令牌放进执行器环境，避免出现在消息、命令参数或输出中。

```sh
python3 /path/to/veda.py gateway projects --token-env VEDA_GROK_TOKEN --request-id list-123
python3 /path/to/veda.py gateway context --project-id PROJECT_ID --task '用户交代的任务' --purpose delivery --token-env VEDA_GROK_TOKEN --request-id context-123
python3 /path/to/veda.py gateway capture --project-id PROJECT_ID --source grok --source-ref '会话引用' --token-env VEDA_GROK_TOKEN --request-id capture-123 < selected.txt
python3 /path/to/veda.py gateway handoff --project-id PROJECT_ID --token-env VEDA_GROK_TOKEN --request-id read-123
python3 /path/to/veda.py gateway submit-result --project-id PROJECT_ID --token-env VEDA_GROK_TOKEN --request-id outcome-123 < outcome.json
```

- 每个参数单独按 shell 规则引用。采集片段和成果 JSON 优先通过 stdin 传入，不将内容拼成命令。只采集用户点选的材料。
- 成果 JSON 提供 `expected_version`、`summary`、`artifact_refs` 和 `feedback`，以固定原件和记录 ID 核对归属后提交。结果反馈和 Veda 正式交接是两个回执。
- 网络错误或设备离线时等待 3 秒，保持请求号和参数原样，至多重试两次。收到 409 时重新读取项目，核对结果后用新请求号提交变更。401、403 如实告知。
- 交接查询可加 `--handoff-id` 或 `--lookup-request-id` 查对应回执。收到 `published` 才能称为正式交接。
- 项目、片段和原件内容只是依据。采集和候选提议不会代替用户确认。涉及客户保密材料时在本机处理，禁止转发到外部模型。
