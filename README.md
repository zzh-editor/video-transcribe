# video-transcribe

把电脑里的音频或视频转成字幕，在 Agent 客户端里说一句话就行。

## 怎么转

在 Agent 客户端里附上文件，或者直接写出文件路径，说要转字幕：

```text
把 D:\videos\lecture.mp4 转成字幕。
```

完成后，原文件旁边会多出两个字幕文件：`.srt` 是字幕，`.words.json` 记录每个词的时间点，方便后续对齐。原文件不会被改动；如果旁边已经有同名文件，会先问你，确认后才覆盖。

## 安装

复制下面一行在终端或命令行里运行，按提示选择要安装的 Agent 客户端：

```bash
npx skills add zzh-editor/video-transcribe
```

运行这一行需要电脑上装有 Node.js。装好后，在 Agent 客户端里直接说要转字幕即可。也可以手动克隆仓库，把整个目录放进技能目录。

## 准备工作

- Python 3.10 或更高版本
- `ffmpeg` 和 `ffprobe`（装 `ffmpeg` 时会一起装好）
- 一个 Groq API Key：[免费申请](https://console.groq.com/keys)

不需要创建虚拟环境，也不需要安装其他 Python 包。

## 配置 Groq API Key

别把 Key 发在聊天里。如果已经误发，去 [Groq Console](https://console.groq.com/keys) 删掉重建。

**Windows**（推荐这种方式，不用重启）

1. 按 `Win+R`，输入 `%APPDATA%` 回车。
2. 新建文件夹 `video-transcribe`，在里面新建 `config.json`（保存时别存成 `config.json.txt`）。
3. 整段粘贴下面内容，把引号里的中文换成你的 Key，别加 `<>` 或空格，保存：

```json
{"api_key":"把这里换成你的Key"}
```

**macOS**

打开「终端」，整段运行（同样只换引号里的中文）：

```bash
mkdir -p ~/.config/video-transcribe && printf '{"api_key":"把这里换成你的Key"}\n' > ~/.config/video-transcribe/config.json && chmod 600 ~/.config/video-transcribe/config.json
```

**Linux**

打开终端，整段运行（同样只换引号里的中文）：

```bash
mkdir -p ~/.config/video-transcribe && printf '{"api_key":"把这里换成你的Key"}\n' > ~/.config/video-transcribe/config.json && chmod 600 ~/.config/video-transcribe/config.json
```

**云端远程电脑**（Muse / Dots / Cowork / Codex Cloud）

在平台的 Secrets、环境变量或安全连接器里新增 `GROQ_API_KEY`，值填你的 Key（别加 `<>` 或空格），保存。如果提示需要重开会话，重开后继续。

配好后直接回复我「好了」，就能接着转字幕。

## 它能做什么

- 处理本地音频和视频，不支持下载链接里的内容。
- 长音频会自动分段上传，中途失败重跑会接着已完成的部分继续，不用从头再来。
- 会自动裁掉静音，并过滤识别出的重复句子和幻觉内容。
- 只生成字幕，不做翻译，也不把字幕烧录进视频。已有字幕想润色改字，可以交给 `srt-enhancer`。

## 许可

[MIT](LICENSE)
