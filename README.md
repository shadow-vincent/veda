# Veda

**Veda 是面向人和 AI 助手的本地项目记忆与交接工具。** 它把项目采用的判断、判断所依据的原件、固定版本的交付物和上次工作的停点放进同一份底账。开启一个新会话后，助手可以按任务找回这些材料，核对出处并继续工作。

比如，一份方案修订到一半，客户已经确认了一个口径，另一个仍待答复。交接时，把要继续修改的方案固定到具体版本，把已确认的口径和待答复的问题分别记下来。下次只需要告诉助手项目名和任务，它就能取回对应的判断和原件，告诉你从哪一步继续。

## 先完成一次交接

1. 从 [发布页](https://github.com/shadow-vincent/veda/releases) 下载空白安装包 `Veda-Mini-<版本>.zip` 和对应的 `.sha256`，将安装包完整解压到一个新的本机目录。文件名带有 `-source` 的 ZIP 用于开发。电脑需要 Python 3.10 或更新版本，也可以安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)。首次启动可能联网安装依赖。
2. macOS 打开 **打开 Veda.command**，Windows 打开 **打开 Veda.cmd**，Linux 在解压目录运行 `sh "打开 Veda.sh"`。浏览器会打开本机核查窗。终端入口和排查方法见 [开始使用](开始使用.md)。
3. 创建一个试用项目，上传一份 Markdown 或 Office 文件。在核查窗点 **完成交接**，选择该文件作为下次续改稿，填写完成事项、待核对问题和下一步。
4. 在核查窗点 **接入助手**，把生成的 MCP 配置合并进客户端设置。开启一个新会话，让助手找回试用项目的交接、固定文件和待核对问题。用核查窗对照它返回的文件版本和出处。

发行 ZIP 带有空库初始化清单，首次启动会在解压目录创建独立的 SQLite 库。源码使用者可先运行 `python3 veda.py release` 自行构建该 ZIP。

## 架构

```mermaid
flowchart TD
    UI["浏览器核查窗"] --> HTTP["本机 HTTP / REST"]
    Agent["Codex、Claude Code 等 MCP 客户端"] --> MCP["本机 MCP"]
    CLI["CLI"] --> Domain["项目、依据、判断、交接与复核"]
    HTTP --> Domain
    MCP --> Domain
    Domain --> Vault[("SQLite 便携库")]
    Core["可选模型分析与本机向量检索"] --> Domain
```

Web 核查窗和 MCP 使用同一套业务校验与 SQLite 底账。判断有修订历史，原件有资产 ID 和 SHA-256 指纹，交接会指向下次要修改的固定版本。助手按任务检索，先得到简报，再按需读取证据和原文。项目可单独导出，整库可通过快照搬到另一台机器。模块关系、写入流程和数据边界见 [架构说明](ARCHITECTURE.md)。

Web 和 HTTP MCP 默认监听本机回环地址。单人试用使用本机兼容模式，共享访问时请参考手册启用项目范围令牌和强制鉴权。基础交接无需模型 API。实验性模型分析受项目外发策略约束，接入的助手本身仍按其客户端的数据策略处理取回的内容。 [使用手册](使用手册.md)

## 开发

```sh
uv sync --locked
uv run --locked python -m pytest -q
```

发布包由 `python3 veda.py release` 从明确的文件清单构建。完整命令、助手接入、备份和迁移见 [使用手册](使用手册.md)。

## 许可证

[MIT](LICENSE)
