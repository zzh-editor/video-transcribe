# 排障、参数与交接

自定义参数、重放、报错/告警或 `srt-enhancer` 交接时读取；缺 Key/鉴权见 `references/setup-groq-key.md`。

## 路径与缓存
- `<skill_dir>` 为技能根目录；保持当前目录（macOS/Linux 可用 `python3`）。
- 默认 `<cache_dir>`：POSIX `$XDG_CACHE_HOME/video-transcribe`（回退 `/tmp/video-transcribe`）；Windows `%LOCALAPPDATA%\video-transcribe\cache`（回退 `%TEMP%\video-transcribe`）。

## 可选 CLI 参数
默认 `language=auto`、`max_line_vw=50`、`--resume`，输出 4 行摘要（告警 5 行）；全表见 `--help`：
| 参数 | 用途 |
| --- | --- |
| `--output-dir <d>` | 输出目录（默认源目录） |
| `--language <code>` | ISO-639-1（`zh`/`en` 等），默认 `auto` |
| `--max-line-vw <n>` | 单行宽上限（`>=10`，`F/W`=2 其余 1），默认 `50` |
| `--prompt <s>` | 专名词表（`<224 tokens`，不截断） |
| `--overwrite` | 已确认覆盖 `.srt`/`.words.json` |
| `--allow-over-quota` | 已确认 `duration_uploaded_s>7200s` |
| `--silence-abs-floor <f>` | 静音绝对底噪（默认 `500.0`） |
| `--no-hallucination-filter` | 关幻觉过滤 |
| `--cache-dir <d>` | 自定义缓存目录 |
| `--keep-cache` | 留 `.wav`（默认删，留 JSON LRU 10） |
| `--debug-dir <d>` | 导出 `manifest.json`/`cleanup_report.json` |
| `--resume`/`--no-resume` | `--no-resume` 删建 `<job_dir>` 重跑 |
| `--replay-raw <job_dir>` | 省 `<input_path>`，不调 API 重放 |
| `--json-summary` | `stdout` 仅单条 JSON |

`--replay-raw` 须含 `manifest.json` 与 `raw_chunks/`（禁用 `--debug-dir`），受 `--overwrite`（`6`）约束；已有 `locked_language` 时忽略 `--language`；LRU 淘汰报 `1`/`REPLAY_JOB_NOT_FOUND`；已裁静音不可重放。

## 退出码
`status`：`0->ok`、`8->paused`、其余 `->error`。
| 码 | `error_code` / `warnings` | 处置 |
| --- | --- | --- |
| `0` | `ALL_SILENCE`,`HIGH_SILENCE_TRIM`,`HIGH_DROP_RATIO`,`OVERLONG_ATOM_KEPT`,`RATIO_TIME_FALLBACK` | 全静音写空；裁 `>85%` 降 `--silence-abs-floor`；弃 `>15%` 查 `cleanup_report.json` 或 `--no-hallucination-filter` |
| `1` | `INPUT_NOT_FOUND`,`NO_AUDIO_STREAM`,`DISK_LOW`,`CACHE_NOT_WRITABLE`,`FFMPEG_FAILED`,`FFMPEG_BANDPASS_FAILED`,`FFPROBE_INVALID_JSON`,`INVALID_BASE_WAV`,`CHUNK_TOO_LARGE`,`REPLAY_JOB_NOT_FOUND`,`MANIFEST_INVALID`,`REPLAY_CHUNK_MISSING`,`INVALID_BASE_URL`,`NETWORK_ERROR`,`PAYLOAD_TOO_LARGE_413`,`SERVER_5XX`,`RATE_LIMIT_EXHAUSTED`,`REDIRECT_REJECTED`,`UNSUPPORTED_PROXY`,`HTTP_<n>`,`UNEXPECTED_ERROR` | `5xx`/网络/瞬时429 重跑复用；`413` 查分片或代理上限；禁 SOCKS/认证代理/`3xx` |
| `2` | `MISSING_INPUT`,`INVALID_ARGS`,`OUT_OF_SCOPE_URL`,`OUT_OF_SCOPE_FILE` | 拒 URL 及 `.srt/.vtt/.ass/.ssa/.sub/.lrc/.txt/.json/.md` |
| `3` | `MISSING_FFMPEG`,`PY_TOO_OLD` | 装 Python 3.10+、`ffmpeg`/`ffprobe` |
| `4` | `AUTH_ERROR` | 见 `references/setup-groq-key.md` |
| `5` | `QUOTA_EXHAUSTED` | `Retry-After>120s`/配额词/累计等 `>180s`；冷却重跑续传 |
| `6` | `OUTPUT_EXISTS` | 确认覆盖加 `--overwrite` |
| `7` | `MISSING_WORDS_FIELD`,`INVALID_RESPONSE` | 查代理是否剥离 `words` |
| `8` | `OVER_QUOTA_GATE`,`LANGUAGE_UNRESOLVED` | 门控暂停（非交互或取消）；补 `--allow-over-quota`/`--language` |

## 安全与代理
- 凭据：`GROQ_API_KEY`→`config.json`（见 `output-schema.md`）；`GROQ_API_BASE` 填根 URL（无 `/openai/v1`）覆盖 `api_base`；不校验 `gsk_` 前缀。
- 支持大小写 `HTTP(S)_PROXY`/`NO_PROXY`、`SSL_CERT_FILE`/`REQUESTS_CA_BUNDLE`；禁在技能目录建 `venv/`、`.env`、symlink 或缓存。

## `srt-enhancer` 交接
- 有提问工具：弹窗问“交接 `srt-enhancer` 润色 / 结束”。
- 纯文本：1. 润色 2. 结束。
- 非交互：输出绝对路径及 `@srt-enhancer`。

同意后查宿主已装技能：已装则调用并**仅传 `.srt` 绝对路径**（改字后 `.words.json` 对齐不保证）；未装给 [Srt-Enhancer](https://github.com/zzh-editor/Srt-Enhancer)。禁 `git clone`，异常不改现有产物。
