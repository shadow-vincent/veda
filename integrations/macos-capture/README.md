# 把选中的 ChatGPT 文本送入 Veda

1. 启动 Veda。默认核查窗地址为 `http://127.0.0.1:8765`。
2. 在 Veda 安装目录执行 `python3 veda.py --vault /path/to/vault token create --actor-id macos-capture --actor-type capture --role write --project '*'`。全库范围允许直接进入全局收件箱。若只允许采集至单一项目，将 `'*'` 替换成项目 ID，并在快捷指令中设置同一项目 ID。
3. 在 macOS「钥匙串访问」新建密码项目，服务名为 `veda-macos-capture`，密码填签发回执中的 `token`。也可在本机执行器的受保护环境设置 `VEDA_CAPTURE_TOKEN`。
4. 新建快捷指令「存入 Veda」，启用在「快速操作」或「服务菜单」接收文本。添加「运行 Shell 脚本」，将输入设为「传入 stdin」，命令填 `/bin/sh '/path/to/veda/integrations/macos-capture/capture.sh'`。固定项目时，在命令前加 `VEDA_CAPTURE_PROJECT_ID='PROJECT_ID'`。可加「显示结果」以查看回执。
5. 在 ChatGPT 中选中文本后主动运行快捷指令。核查窗的「认知收件箱」会显示新片段，JSON 回执含 `event_id`。重复提交同一文本会返回原事件。脚本只处理当次 stdin 中收到的内容。

普通内容默认标记为 `internal`。单次敏感采集可在快捷指令的命令前设置 `VEDA_CAPTURE_SENSITIVITY=confidential`。若 Veda 使用其他本地端口，设置 `VEDA_CAPTURE_PORT`。令牌遗失时在「连接与令牌」吊销并签发替代令牌。
