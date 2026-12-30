# 输出契约与 Schema

核对 `stdout` 摘要、产物、`config.json` 或缓存/调试 JSON 时读取。

## `stdout` 与 `--json-summary`
无 `--json-summary` 且码 `0` 输出 4 行（告警加第 5 行 ` | ` 分隔；`silence_trimmed_ratio` 为 `0.0–1.0`；`dropped=dropped_segments/raw_segments`）：
```text
srt_path: /abs/video.srt
words_json_path: /abs/video.words.json
job_dir: /abs/cache/<job_key>
summary: language=zh duration_orig_s=54.033 duration_uploaded_s=54.033 silence_trimmed_ratio=0.0 chunks=1 cached=0 cues=21 dropped=0/21
warnings: ...
```
有 `--json-summary` 时错误/告警走 `stderr`，`stdout` 仅单条 JSON（`argparse` 码 `2` 仅写 `stderr`）：
```json
{"status":"ok|paused|error","exit_code":0,"error_code":null,"input":"abs|null","srt_path":"abs|null","words_json_path":"abs|null","job_dir":"abs|null","language":"str|null","duration_orig_s":0,"duration_uploaded_s":0,"silence_trimmed_ratio":0,"chunks_total":0,"chunks_cached":0,"raw_segments":0,"dropped_segments":0,"cues_out":0,"warnings":[]}
```

## `<input_stem>.srt`
- UTF-8 无 BOM、`\n`、序号自 `1`、`HH:MM:SS,mmm --> HH:MM:SS,mmm`，单调不重叠且 `end>start`。
- 单行无 `\n`/`\r`。软上限 `max_line_vw=50`（`F/W`=2 其余 1）；超长单原子保留并告警 `OVERLONG_ATOM_KEPT`。

## `<input_stem>.words.json`
顶层 `list[dict]`：
```json
[{"start":0.0,"end":0.6,"text":"你可以看到","words":[{"word":"你可以","start":0.0,"end":0.24},{"word":"看到","start":0.24,"end":0.6}]}]
```
导出前校验 6 项不变量（改写 `.srt` 后 5、6 不保证）：
1. 顶层 `list[dict]`，`text` 单行、`words` 非空。
2. 每词 `word.strip()!=""`。
3. `start`/`end` 有限数值。
4. `seg.start-1e-6<=word.start<word.end<=seg.end+1e-6`（词间单调由规范化保证）。
5. 每段 `(start,end)` 与 `.srt` 毫秒对齐，全局无两段同时 `|s1-s2|<=0.1` 且 `|e1-e2|<=0.1`。
6. 段内 `word` 去空白与 `\u200b` 拼接等于 `seg["text"]` 同处理结果。

## `config.json`
POSIX `$XDG_CONFIG_HOME/video-transcribe/config.json` 或 `~/.config/video-transcribe/config.json`（建议 `0600`）；Windows `%APPDATA%\video-transcribe\config.json`（回退 `~/.config/video-transcribe/config.json`）。
```json
{"api_key":"str","api_base":"str (opt, root URL, default https://api.groq.com)"}
```

## `manifest.json`（`<cache_dir>/<job_key>/` 及 `--debug-dir`）
```json
{"job_key":"","schema_version":"1.0","created_at":"","env":{"python":"","platform":"","ffmpeg":"","ffprobe":"","input":"","cache_dir":""},"media":{"input_path":"abs","input_stem":"","base_start_time":0,"duration_orig_s":0,"sample_rate":16000},"params":{},"locked_language":null,"edl":{"sample_rate":16000,"total_orig_samples":0,"total_packed_samples":0,"entries":[],"hard_break_orig_s":[]},"rms_profile":{"hop_s":0.02,"thr":500,"rms":[]},"chunks":[{"index":0,"filename":"","packed_start_sample":0,"packed_end_sample":0,"overlap_fallback":false,"status":"pending|done","bytes_size":0,"x_groq_id":null,"language":null,"ratelimit_headers":{}}]}
```
内部字段/阈值以 `scripts/*.py` 为准；默认 `<cache_dir>` 见 `references/troubleshooting.md`。

## `cleanup_report.json`（仅 `--debug-dir`）
`[{"start":0,"end":1,"text":"","action":"removed|clamped|split","reason_code":""}]`
- `pad_interior`:`removed`/`split`；`ratio_time_fallback`:`split`；`stretched_clamp`/`overlong_atom_kept`:`clamped`。
- `blacklist`/`repeat_loop`/`prompt_echo`/`offspeech_energy`/`density_high`/`density_sparse`/`quality_metrics_joint`/`overlap_trim`:`removed`。
