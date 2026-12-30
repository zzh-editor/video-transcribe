# video-transcribe

把本地音视频用 Groq `whisper-large-v3` 转成严格单行的 `.srt` 和逐词时间戳 `.words.json`。全流程在一个 Python 脚本里完成：抽音轨、裁静音、分片上传、过滤幻觉与重复、按视觉宽度断句、校验后导出。

## 边界

- 只处理本地音频、视频文件，拒绝 URL 和字幕/文本类输入。
- 已有 `.srt` 的润色改字交给 `srt-enhancer`，本技能不覆盖、不重写已有字幕。
- 不下载媒体，不烧录硬字幕，不做翻译。
- 不在对话、命令或日志里打印 API Key。

## 环境要求

- Python 3.10+
- `ffmpeg` 和 `ffprobe` 在 `PATH` 中
- Groq API Key（[免费申请](https://console.groq.com/keys)）

不需要建 `venv`，不安装第三方 Python 包，只用标准库；Windows/macOS/Linux 均可。

## 安装

把整个目录放到 Agent 客户端的技能目录，例如：

```text
~/.agents/skills/video-transcribe/
```

目录内需要保留 `SKILL.md`、`scripts/`、`references/`、`assets/`。

## 配置 API Key

优先级：环境变量 `GROQ_API_KEY`，其次 `config.json`。

- Windows：`%APPDATA%\video-transcribe\config.json`
- macOS/Linux：`~/.config/video-transcribe/config.json`（建议 `chmod 600`）

```json
{"api_key": "你的Key"}
```

可选字段 `api_base`（根 URL，默认 `https://api.groq.com`，不要带 `/openai/v1`）。各平台和云端环境的详细引导见 `references/setup-groq-key.md`。

## 使用

在 Agent 客户端里直接让技能处理本地文件：

```text
把 D:\videos\lecture.mp4 转成字幕。
```

也可以直接跑脚本（默认输出到输入文件同目录）：

```bash
python -B "<skill_dir>/scripts/transcribe.py" "<input_path>"
```

成功时 `stdout` 输出 4 行摘要（有告警加第 5 行）：

```text
srt_path: /abs/video.srt
words_json_path: /abs/video.words.json
job_dir: /abs/cache/<job_key>
summary: language=zh duration_orig_s=54.033 duration_uploaded_s=54.033 silence_trimmed_ratio=0.0 chunks=1 cached=0 cues=21 dropped=0/21
```

## 处理流程

1. `ffprobe` 校验媒体，抽取 16kHz 单声道 WAV。
2. RMS 能量分析裁剪静音，按静音区段切分；单片上限 720 秒且不超过 24MB，超限时带重叠兜底切分。
3. 分片上传 Groq，原始响应缓存在 `<job_dir>`，默认 `--resume` 复用已完成分片。
4. 清理识别结果：黑名单、重复循环、提示词回声、非语音能量、密度异常、重叠裁剪等；导出前校验时间轴单调、词级对齐和文本拼接不变量。
5. 按 `--max-line-vw` 视觉宽度断句，输出 UTF-8 无 BOM、单行、单调不重叠的 `.srt` 和 `.words.json`。
6. 默认删除中间 WAV，缓存 JSON 按 LRU 保留 10 个。

## 输出

- `<input_stem>.srt`：序号从 1 开始，`HH:MM:SS,mmm --> HH:MM:SS,mmm`，每条单行，默认视觉宽度上限 50（`F/W` 记 2，其余记 1）。超长不可拆原子保留并给出 `OVERLONG_ATOM_KEPT` 告警。
- `<input_stem>.words.json`：顶层数组，每段包含 `start`、`end`、`text`、`words`，词级时间戳与 `.srt` 毫秒对齐。
- 已有同名输出时默认拒绝，确认覆盖后加 `--overwrite`。

Schema 细节见 `references/output-schema.md`。

## 常用参数

完整列表见 `--help`，常用项：

| 参数 | 作用 |
| --- | --- |
| `--output-dir <d>` | 指定输出目录，默认源目录 |
| `--language <code>` | ISO-639-1 语言码，默认 `auto` |
| `--max-line-vw <n>` | 单行视觉宽度上限，默认 `50` |
| `--prompt <s>` | 专名词表提示（少于 224 tokens） |
| `--overwrite` | 覆盖已有 `.srt` / `.words.json` |
| `--allow-over-quota` | 有声时长超过 7200 秒时继续 |
| `--silence-abs-floor <f>` | 静音底噪阈值，默认 `500.0` |
| `--no-hallucination-filter` | 关闭幻觉过滤 |
| `--keep-cache` | 保留中间 WAV |
| `--debug-dir <d>` | 导出 `manifest.json` 和 `cleanup_report.json` |
| `--no-resume` | 删除并重建任务缓存后重跑 |
| `--replay-raw <job_dir>` | 不调 API，用缓存原始响应重放后续处理 |
| `--json-summary` | `stdout` 只输出单条 JSON 摘要 |

## 退出码

| 码 | 含义 |
| --- | --- |
| `0` | 成功（可能带告警，全部静音时输出空字幕） |
| `1` | 输入/环境/网络/服务端错误，多数可直接重跑复用缓存 |
| `2` | 参数错误，或输入属于拒收的 URL / 文件类型 |
| `3` | 缺 `ffmpeg`/`ffprobe`，或 Python 版本过低 |
| `4` | Key 缺失或鉴权失败，见 `references/setup-groq-key.md` |
| `5` | 配额耗尽，冷却后重跑会续传 |
| `6` | 输出文件已存在，确认后加 `--overwrite` |
| `7` | 响应字段缺失或格式异常，常见于代理剥离 `words` |
| `8` | 需人工确认的门控暂停（超时长或语言未定） |

排障步骤、代理配置和告警处置见 `references/troubleshooting.md`。

## 交接 `srt-enhancer`

转录完成后可以询问是否调用本地 `srt-enhancer` 润色 `.srt`。只传 `.srt` 绝对路径；修改后的文字不再保证与 `.words.json` 对齐。未安装时给出 [Srt-Enhancer](https://github.com/zzh-editor/Srt-Enhancer) 仓库地址，不自动 clone。

## 参考文档

- `references/setup-groq-key.md`：各平台 API Key 配置
- `references/troubleshooting.md`：参数、退出码、代理、交接
- `references/output-schema.md`：`stdout`、JSON 摘要、输出文件与缓存 Schema

## 许可

[MIT](LICENSE)
