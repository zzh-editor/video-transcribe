---
name: video-transcribe
description: 将本地音视频转录为单行 .srt 与 .words.json（Groq whisper-large-v3）。不用于已有 SRT 润色、字幕或语音翻译、URL 下载、硬字幕烧录。
---

1. 仅处理本地音视频；已有 `.srt` 润色改用 `srt-enhancer`，URL/翻译/烧录拒绝。禁索要或写入明文 Key。
2. 默认执行（同目录输出，上传音频至 Groq，不建 `venv`）：
   `python -B "<skill_dir>/scripts/transcribe.py" "<input_path>"`
3. 缺 Key 读 `references/setup-groq-key.md`；参数/报错/交接读 `references/troubleshooting.md`；格式读 `references/output-schema.md`。
4. 成功后汇报路径与 `summary`/`warnings`，问是否调本地 `srt-enhancer` 润色 `.srt`。
