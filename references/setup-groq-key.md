# Groq API Key 配置引导

缺 Key 或鉴权失败（401/403）时读取。

## 给 Agent 的输出规则
- 判断环境（Windows/macOS/Linux/云端远程电脑），**只发匹配的一段**。
- 说人话：禁提 `退出码 4`、`GROQ_API_BASE`、`PYTHONDONTWRITEBYTECODE`、`--json-summary`，禁让用户回贴命令输出。
- 占位符只写 `把这里换成你的Key`（**禁写 `<>`**），提醒：整段替换引号内中文，别加 `<>`/空格，保留英文双引号。
- 开头提醒：别把 Key 发聊天里（若已误发，拒回显/写入，提示去 [Groq Console](https://console.groq.com/keys) 删掉重建）；附免费申请链接。
- 已配置仍 401/403：优先让用户查是否多粘 `<>`/空格/多余引号，或设环境变量后未重开软件。
- 结尾一句：“配好后直接回复我「好了」，我接着帮你转字幕。”

## Windows
方式 1（推荐，免重启）：
1. 按 `Win+R` 输 `%APPDATA%` 回车。
2. 新建文件夹 `video-transcribe`，内建 `config.json`（勿存成 `.json.txt`），写入保存（整段换掉引号内中文，别加 `<>`/空格）：
```json
{"api_key":"把这里换成你的Key"}
```
方式 2（CMD/PowerShell 通用）：按 `Win+R` 输 `cmd` 回车运行，看到“成功”后重开客户端：
```bat
setx GROQ_API_KEY "把这里换成你的Key"
```

## macOS
方式 1（推荐，免重启）：开「终端」运行（换掉引号内中文，别加 `<>`/空格）：
```bash
mkdir -p ~/.config/video-transcribe && printf '{"api_key":"把这里换成你的Key"}\n' > ~/.config/video-transcribe/config.json && chmod 600 ~/.config/video-transcribe/config.json
```
方式 2（重开终端/客户端生效）：`echo 'export GROQ_API_KEY="把这里换成你的Key"' >> ~/.zshrc`

## Linux
方式 1（推荐，免重启）：
```bash
mkdir -p ~/.config/video-transcribe && printf '{"api_key":"把这里换成你的Key"}\n' > ~/.config/video-transcribe/config.json && chmod 600 ~/.config/video-transcribe/config.json
```
方式 2（重开终端生效，zsh 改 `~/.zshrc`）：`echo 'export GROQ_API_KEY="把这里换成你的Key"' >> ~/.bashrc`

## 云端远程电脑（Muse/Dots/Cowork/Codex Cloud）
在平台的 **Secrets / 环境变量 / 安全连接器** 新增 `GROQ_API_KEY` 填入 Key（别加 `<>`/空格）保存；勿发聊天里或存入技能目录。如提示需重开会话，新开后继续。
