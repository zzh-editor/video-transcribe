#!/usr/bin/env python3
"""CLI entrypoint and orchestrator for video-transcribe.

Uses only Python 3.10+ stdlib plus system ffmpeg/ffprobe.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import audio_pipeline as ap  # noqa: E402
import groq_client as gc  # noqa: E402
import subtitle_format as sf  # noqa: E402

SCHEMA_VERSION = "1.0"
PIPELINE_VERSION = "1.0"
OVER_QUOTA_LIMIT_S = 7200.0
DROP_WARN_RATIO = 0.15
TRIM_WARN_RATIO = 0.85
CACHE_LRU_KEEP = 10
SAMPLE_CHUNK_BYTES = 65536
FULL_HASH_THRESHOLD = SAMPLE_CHUNK_BYTES * 3  # 192 KB

OUT_OF_SCOPE_SUFFIXES = {".srt", ".vtt", ".ass", ".ssa", ".sub", ".lrc", ".txt", ".json", ".md"}
URL_PREFIXES = ("http://", "https://", "ftp://", "rtsp://", "rtmp://", "file://")

ASSETS_DIR = SCRIPT_DIR.parent / "assets"
T2S_MAP_PATH = ASSETS_DIR / "t2s_map.json"


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _log_err(msg: str, secret: str | None = None) -> None:
    print(gc.redact_secret(msg, secret), file=sys.stderr)


def _set_private_mode(path: Path, is_dir: bool) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(ap.fs_path(path), 0o700 if is_dir else 0o600)
    except OSError:
        pass


def default_cache_dir() -> Path:
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            return Path(local_app) / "video-transcribe" / "cache"
        return Path(tempfile.gettempdir()) / "video-transcribe"
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(xdg) / "video-transcribe"
    return Path("/tmp/video-transcribe")


def atomic_write_bytes(path: Path, data: bytes, *, private: bool = False) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if private:
        _set_private_mode(p.parent, is_dir=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    try:
        with open(ap.fs_path(tmp), "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if private:
            _set_private_mode(tmp, is_dir=False)
        os.replace(ap.fs_path(tmp), ap.fs_path(p))
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def atomic_write_json(path: Path, obj: object, *, private: bool = True) -> None:
    raw = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, raw, private=private)


def load_manifest(job_dir: Path) -> dict:
    p = Path(job_dir) / "manifest.json"
    return json.loads(p.read_text(encoding="utf-8"))


def save_manifest(job_dir: Path, manifest: dict) -> None:
    atomic_write_json(Path(job_dir) / "manifest.json", manifest, private=True)


def compute_job_key(input_path: Path, params: dict) -> str:
    """Deterministic cache key using size + head/mid/tail 64 KB sha256 (full if <192 KB), no mtime."""
    p = Path(input_path)
    st = os.stat(ap.fs_path(p))
    size = st.st_size
    h = hashlib.sha256()
    h.update(f"size:{size}\n".encode("utf-8"))

    with open(ap.fs_path(p), "rb") as fh:
        if size < FULL_HASH_THRESHOLD:
            while True:
                blk = fh.read(SAMPLE_CHUNK_BYTES)
                if not blk:
                    break
                h.update(blk)
        else:
            h.update(fh.read(SAMPLE_CHUNK_BYTES))
            mid_off = max(0, (size // 2) - (SAMPLE_CHUNK_BYTES // 2))
            fh.seek(mid_off)
            h.update(fh.read(SAMPLE_CHUNK_BYTES))
            fh.seek(max(0, size - SAMPLE_CHUNK_BYTES))
            h.update(fh.read(SAMPLE_CHUNK_BYTES))

    # Hash only parameters affecting preprocessing or uploaded Groq request.
    key_params = {
        "pipeline_ver": PIPELINE_VERSION,
        "sample_rate": ap.SAMPLE_RATE,
        "silence_abs_floor": float(params.get("silence_abs_floor", ap.DEFAULT_ABS_FLOOR)),
        "head_s": ap.DEFAULT_HEAD_S,
        "tail_s": ap.DEFAULT_TAIL_S,
        "pad_s": ap.DEFAULT_PAD_S,
        "max_chunk_s": ap.DEFAULT_MAX_CHUNK_S,
        "max_bytes": ap.DEFAULT_MAX_BYTES,
        "model": str(params.get("model", gc.DEFAULT_MODEL)),
        "language": str(params.get("language", "auto")).lower(),
        "prompt_hash": hashlib.sha256(str(params.get("prompt") or "").encode("utf-8")).hexdigest()[:16],
    }
    h.update(json.dumps(key_params, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return h.hexdigest()[:24]


def _get_tool_version(tool: str) -> str:
    try:
        res = subprocess.run(
            [tool, "-version"],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        first = (res.stdout or "").splitlines()
        return first[0].strip() if first else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def preflight(input_path: Path | None, cache_dir: Path, estimated_dur_s: float = 0.0) -> dict:
    """Verify Python >= 3.10, ffmpeg/ffprobe availability, writable cache dir, and disk headroom."""
    if sys.version_info < (3, 10):
        raise RuntimeError(f"PY_TOO_OLD:Python 3.10+ required, found {sys.version.split()[0]}")

    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")
    if not ffmpeg_path or not ffprobe_path:
        missing = [name for name, p in (("ffmpeg", ffmpeg_path), ("ffprobe", ffprobe_path)) if not p]
        raise RuntimeError(f"MISSING_FFMPEG:Missing required system tool(s): {', '.join(missing)}")

    cache_dir.mkdir(parents=True, exist_ok=True)
    _set_private_mode(cache_dir, is_dir=True)
    probe_file = cache_dir / ".write_probe.tmp"
    try:
        probe_file.write_bytes(b"ok")
        probe_file.unlink()
    except OSError as exc:
        raise RuntimeError(f"CACHE_NOT_WRITABLE:Cache dir not writable ({cache_dir}): {exc}") from exc

    if estimated_dur_s > 0.0:
        est_wav_bytes = estimated_dur_s * ap.BYTES_PER_SECOND
        need_bytes = int(est_wav_bytes * 2.2)
        try:
            free_bytes = shutil.disk_usage(cache_dir).free
            if free_bytes < need_bytes:
                raise RuntimeError(
                    f"DISK_LOW:Insufficient disk space in {cache_dir}: "
                    f"free={free_bytes // (1024 * 1024)} MB, need~={need_bytes // (1024 * 1024)} MB"
                )
        except OSError:
            pass

    return {
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "ffmpeg": _get_tool_version("ffmpeg"),
        "ffprobe": _get_tool_version("ffprobe"),
        "input": str(input_path) if input_path else None,
        "cache_dir": str(cache_dir),
    }


def prune_cache_lru(cache_dir: Path, keep: int = CACHE_LRU_KEEP, protect_dir: Path | None = None) -> int:
    """Keep the most recently updated `keep` job directories under cache_dir."""
    if not cache_dir.is_dir():
        return 0
    protect = protect_dir.resolve() if protect_dir else None
    jobs: list[tuple[float, Path]] = []
    for child in cache_dir.iterdir():
        if not child.is_dir():
            continue
        mf = child / "manifest.json"
        if not mf.is_file():
            continue
        try:
            mtime = mf.stat().st_mtime
        except OSError:
            continue
        jobs.append((mtime, child))
    jobs.sort(key=lambda x: x[0], reverse=True)
    removed = 0
    for _, job_p in jobs[keep:]:
        if protect and job_p.resolve() == protect:
            continue
        try:
            shutil.rmtree(ap.fs_path(job_p), ignore_errors=False)
            removed += 1
        except OSError:
            pass
    return removed


def _load_t2s_assets() -> tuple[dict[str, str], set[str]]:
    if not T2S_MAP_PATH.is_file():
        return {}, set(sf.KNOWN_HALLUCINATIONS)
    data = json.loads(T2S_MAP_PATH.read_text(encoding="utf-8"))
    t2s_map = dict(data.get("map") or {})
    blacklist = set(data.get("blacklist") or sf.KNOWN_HALLUCINATIONS)
    return t2s_map, blacklist


def _make_summary(
    *,
    status: str,
    exit_code: int,
    error_code: str | None = None,
    input_path: str | None = None,
    srt_path: str | None = None,
    words_json_path: str | None = None,
    job_dir: str | None = None,
    language: str | None = None,
    duration_orig_s: float = 0.0,
    duration_uploaded_s: float = 0.0,
    silence_trimmed_ratio: float = 0.0,
    chunks_total: int = 0,
    chunks_cached: int = 0,
    raw_segments: int = 0,
    dropped_segments: int = 0,
    cues_out: int = 0,
    warnings: list[str] | None = None,
) -> dict:
    def _abs_or_none(p: str | None) -> str | None:
        if not p:
            return None
        return str(Path(p).resolve())

    return {
        "status": status,
        "exit_code": exit_code,
        "error_code": error_code,
        "input": _abs_or_none(input_path),
        "srt_path": _abs_or_none(srt_path),
        "words_json_path": _abs_or_none(words_json_path),
        "job_dir": _abs_or_none(job_dir),
        "language": language,
        "duration_orig_s": round(float(duration_orig_s), 3),
        "duration_uploaded_s": round(float(duration_uploaded_s), 3),
        "silence_trimmed_ratio": round(float(silence_trimmed_ratio), 4),
        "chunks_total": int(chunks_total),
        "chunks_cached": int(chunks_cached),
        "raw_segments": int(raw_segments),
        "dropped_segments": int(dropped_segments),
        "cues_out": int(cues_out),
        "warnings": list(warnings or []),
    }


def _emit_summary(summary: dict, use_json: bool) -> None:
    if use_json:
        print(json.dumps(summary, ensure_ascii=False))
        return
    if summary.get("status") == "ok":
        print(f"srt_path: {summary.get('srt_path')}")
        print(f"words_json_path: {summary.get('words_json_path')}")
        if summary.get("job_dir"):
            print(f"job_dir: {summary.get('job_dir')}")
        print(
            "summary: "
            f"language={summary.get('language')} "
            f"duration_orig_s={summary.get('duration_orig_s')} "
            f"duration_uploaded_s={summary.get('duration_uploaded_s')} "
            f"silence_trimmed_ratio={summary.get('silence_trimmed_ratio')} "
            f"chunks={summary.get('chunks_total')} "
            f"cached={summary.get('chunks_cached')} "
            f"cues={summary.get('cues_out')} "
            f"dropped={summary.get('dropped_segments')}/{summary.get('raw_segments')}"
        )
        warnings = summary.get("warnings") or []
        if warnings:
            print(f"warnings: {' | '.join(str(w) for w in warnings)}")


def _is_url(raw: str) -> bool:
    low = raw.strip().lower()
    return any(low.startswith(pref) for pref in URL_PREFIXES)


def _prompt_user_choice(message: str) -> str:
    _log_err(message)
    try:
        return input().strip()
    except EOFError:
        return ""


def _run_postprocess(
    *,
    chunk_resps: list[dict],
    chunk_specs: list[ap.ChunkSpec],
    edl: ap.EDLManifest,
    base_start_time: float,
    rms: list[float],
    hop_s: float,
    thr: float,
    language: str | None,
    explicit_prompt: str | None,
    max_line_vw: int,
    no_hallucination_filter: bool,
    srt_path: Path,
    words_json_path: Path,
    debug_dir: Path | None,
    manifest: dict,
    warnings: list[str],
) -> tuple[int, int, int]:
    t2s_map, blacklist = _load_t2s_assets()
    audit: list[dict] = []
    all_segs: list[dict] = []
    all_words: list[dict] = []

    for resp, spec in zip(chunk_resps, chunk_specs):
        segs, words = sf.map_chunk_to_original(resp, spec, edl, base_start_time, audit=audit)
        all_segs.extend(segs)
        all_words.extend(words)

    raw_non_empty = sum(1 for s in all_segs if str(s.get("text", "")).strip())
    if no_hallucination_filter:
        kept_segs = all_segs
    else:
        kept_segs, f_audit = sf.filter_hallucinations(
            all_segs,
            rms,
            hop_s,
            thr,
            language=language,
            explicit_prompt=explicit_prompt,
            blacklist=blacklist,
        )
        audit.extend(f_audit)

    dropped = max(0, raw_non_empty - len(kept_segs))
    if raw_non_empty > 0 and (dropped / raw_non_empty) > DROP_WARN_RATIO:
        warnings.append(
            f"HIGH_DROP_RATIO: Dropped {dropped}/{raw_non_empty} segments "
            f"({dropped * 100.0 / raw_non_empty:.1f}% > 15%). Try --no-hallucination-filter or --replay-raw."
        )

    if language == "zh" and t2s_map:
        sf.apply_t2s(kept_segs, all_words, t2s_map)

    cues = sf.assign_words_to_segments(kept_segs, all_words)
    for cue in cues:
        if cue.get("words"):
            clamped = ap.clamp_stretched_words(cue["words"], edl, rms, hop_s, thr, audit=audit)
            cue["words"] = clamped
            cue["start"] = clamped[0]["start"]
            cue["end"] = clamped[-1]["end"]
    cues = sf.segment_single_line(
        cues,
        edl.hard_break_orig_s,
        rms,
        hop_s,
        thr,
        max_line_vw=max_line_vw,
        audit=audit,
    )

    if any(a.get("reason_code") == "overlong_atom_kept" for a in audit):
        warnings.append("OVERLONG_ATOM_KEPT: One or more unbreakable tokens exceeded max_line_vw.")
    if any(a.get("reason_code") == "ratio_time_fallback" for a in audit):
        warnings.append("RATIO_TIME_FALLBACK: Some overlong multi-char words were split proportionally.")

    sf.write_srt(cues, srt_path)
    sf.write_words_json(cues, words_json_path)

    if debug_dir is not None:
        debug_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(debug_dir / "manifest.json", manifest, private=True)
        atomic_write_json(debug_dir / "cleanup_report.json", audit, private=True)

    return raw_non_empty, dropped, len(cues)


def _cleanup_wav_files(job_dir: Path, keep_cache: bool) -> None:
    if keep_cache:
        return
    base_wav = job_dir / "base.wav"
    if base_wav.exists():
        try:
            base_wav.unlink()
        except OSError:
            pass
    chunks_dir = job_dir / "chunks"
    if chunks_dir.is_dir():
        for wav in chunks_dir.glob("*.wav"):
            try:
                wav.unlink()
            except OSError:
                pass
        try:
            if not any(chunks_dir.iterdir()):
                chunks_dir.rmdir()
        except OSError:
            pass


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="transcribe.py",
        description="Transcribe local audio/video via Groq whisper-large-v3 to strict single-line SRT + words.json.",
    )
    p.add_argument("input", nargs="?", help="Local audio/video file path (omit when using --replay-raw).")
    p.add_argument("--output-dir", type=Path, default=None, help="Output directory (defaults to input directory).")
    p.add_argument("--language", default="auto", help="ISO-639-1 language code or 'auto' (default: auto).")
    p.add_argument("--max-line-vw", type=int, default=sf.DEFAULT_MAX_LINE_VW, help="Max visual width per single-line cue (default: 50).")
    p.add_argument("--prompt", default=None, help="Optional domain terminology prompt (< 224 tokens).")
    p.add_argument("--overwrite", action="store_true", help="Allow overwriting existing .srt / .words.json.")
    p.add_argument("--allow-over-quota", action="store_true", help="Proceed when voiced duration exceeds 7,200 s.")
    p.add_argument("--silence-abs-floor", type=float, default=ap.DEFAULT_ABS_FLOOR, help="RMS absolute noise floor (default: 500.0).")
    p.add_argument("--no-hallucination-filter", action="store_true", help="Disable hallucination filtering.")
    p.add_argument("--cache-dir", type=Path, default=None, help="Writable cache directory.")
    p.add_argument("--keep-cache", action="store_true", help="Retain intermediate .wav files after success.")
    p.add_argument("--debug-dir", type=Path, default=None, help="Write manifest.json and cleanup_report.json here.")
    p.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True, help="Reuse cached raw chunks (default: enabled).")
    p.add_argument("--replay-raw", type=Path, default=None, help="Replay post-processing from existing <job_dir> without API calls.")
    p.add_argument("--json-summary", action="store_true", help="Print machine-readable JSON summary to stdout.")
    return p


def _handle_replay(args: argparse.Namespace) -> int:
    job_dir = args.replay_raw
    warnings: list[str] = []
    if not job_dir.is_dir() or not (job_dir / "manifest.json").is_file():
        summary = _make_summary(status="error", exit_code=1, error_code="REPLAY_JOB_NOT_FOUND", job_dir=str(job_dir))
        _log_err(f"Replay job directory invalid: {job_dir}")
        _emit_summary(summary, args.json_summary)
        return 1

    try:
        manifest = load_manifest(job_dir)
    except (OSError, json.JSONDecodeError) as exc:
        summary = _make_summary(status="error", exit_code=1, error_code="MANIFEST_INVALID", job_dir=str(job_dir))
        _log_err(f"Failed to load manifest.json: {exc}")
        _emit_summary(summary, args.json_summary)
        return 1

    media = manifest.get("media") or {}
    orig_input = str(media.get("input_path") or "")
    stem = str(media.get("input_stem") or (Path(orig_input).stem if orig_input else "replay"))
    out_dir = args.output_dir or (Path(orig_input).parent if orig_input else job_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    srt_path = out_dir / f"{stem}.srt"
    words_path = out_dir / f"{stem}.words.json"

    if (srt_path.exists() or words_path.exists()) and not args.overwrite:
        _log_err(f"Output already exists (use --overwrite): {srt_path} / {words_path}")
        summary = _make_summary(
            status="error",
            exit_code=6,
            error_code="OUTPUT_EXISTS",
            input_path=orig_input or None,
            srt_path=str(srt_path),
            words_json_path=str(words_path),
            job_dir=str(job_dir),
        )
        _emit_summary(summary, args.json_summary)
        return 6

    edl = ap.EDLManifest.from_dict(manifest["edl"])
    rms_block = manifest.get("rms_profile") or {}
    rms = list(rms_block.get("rms") or [])
    hop_s = float(rms_block.get("hop_s", 0.02))
    thr = float(rms_block.get("thr", ap.DEFAULT_ABS_FLOOR))
    base_start = float(media.get("base_start_time", 0.0))
    locked_lang = manifest.get("locked_language") or (None if args.language == "auto" else args.language)
    explicit_prompt = args.prompt if args.prompt is not None else (manifest.get("params") or {}).get("prompt")

    chunk_specs = [ap.ChunkSpec.from_dict(c) for c in manifest.get("chunks") or []]
    chunk_resps: list[dict] = []
    raw_dir = job_dir / "raw_chunks"
    for spec in chunk_specs:
        raw_p = raw_dir / f"chunk_{spec.index:04d}.json"
        if not raw_p.is_file():
            _log_err(f"Missing cached raw chunk for replay: {raw_p}")
            summary = _make_summary(status="error", exit_code=1, error_code="REPLAY_CHUNK_MISSING", job_dir=str(job_dir))
            _emit_summary(summary, args.json_summary)
            return 1
        chunk_resps.append(json.loads(raw_p.read_text(encoding="utf-8")))

    raw_n, dropped, cues_out = _run_postprocess(
        chunk_resps=chunk_resps,
        chunk_specs=chunk_specs,
        edl=edl,
        base_start_time=base_start,
        rms=rms,
        hop_s=hop_s,
        thr=thr,
        language=locked_lang,
        explicit_prompt=explicit_prompt,
        max_line_vw=args.max_line_vw,
        no_hallucination_filter=args.no_hallucination_filter,
        srt_path=srt_path,
        words_json_path=words_path,
        debug_dir=args.debug_dir,
        manifest=manifest,
        warnings=warnings,
    )
    for w in warnings:
        _log_err(f"WARNING: {w}")
    summary = _make_summary(
        status="ok",
        exit_code=0,
        input_path=orig_input or None,
        srt_path=str(srt_path),
        words_json_path=str(words_path),
        job_dir=str(job_dir),
        language=locked_lang,
        duration_orig_s=edl.duration_orig_s,
        duration_uploaded_s=edl.duration_packed_s,
        silence_trimmed_ratio=edl.silence_trimmed_ratio,
        chunks_total=len(chunk_specs),
        chunks_cached=len(chunk_specs),
        raw_segments=raw_n,
        dropped_segments=dropped,
        cues_out=cues_out,
        warnings=warnings,
    )
    _emit_summary(summary, args.json_summary)
    return 0


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.max_line_vw < 10:
        _log_err("--max-line-vw must be >= 10")
        _emit_summary(_make_summary(status="error", exit_code=2, error_code="INVALID_ARGS"), args.json_summary)
        return 2

    if args.replay_raw is not None:
        return _handle_replay(args)

    if not args.input:
        _log_err("Missing input media path (or pass --replay-raw <job_dir>).")
        _emit_summary(_make_summary(status="error", exit_code=2, error_code="MISSING_INPUT"), args.json_summary)
        return 2

    if _is_url(args.input):
        _log_err("Out of scope: online URL downloading is not supported. Provide a local media file.")
        _emit_summary(_make_summary(status="error", exit_code=2, error_code="OUT_OF_SCOPE_URL"), args.json_summary)
        return 2

    input_path = Path(args.input)
    if input_path.suffix.lower() in OUT_OF_SCOPE_SUFFIXES:
        _log_err(
            f"Out of scope: '{input_path.suffix}' is not a media file. "
            "For existing SRT polishing, use srt-enhancer."
        )
        _emit_summary(_make_summary(status="error", exit_code=2, error_code="OUT_OF_SCOPE_FILE"), args.json_summary)
        return 2

    if not input_path.is_file():
        _log_err(f"Input file not found: {input_path}")
        _emit_summary(_make_summary(status="error", exit_code=1, error_code="INPUT_NOT_FOUND", input_path=str(input_path)), args.json_summary)
        return 1

    out_dir = args.output_dir or input_path.parent
    srt_path = out_dir / f"{input_path.stem}.srt"
    words_path = out_dir / f"{input_path.stem}.words.json"

    if (srt_path.exists() or words_path.exists()) and not args.overwrite:
        _log_err(f"Output already exists (use --overwrite): {srt_path} / {words_path}")
        _emit_summary(
            _make_summary(
                status="error",
                exit_code=6,
                error_code="OUTPUT_EXISTS",
                input_path=str(input_path),
                srt_path=str(srt_path),
                words_json_path=str(words_path),
            ),
            args.json_summary,
        )
        return 6

    cache_dir = args.cache_dir or default_cache_dir()
    try:
        env_info = preflight(input_path, cache_dir)
    except RuntimeError as exc:
        msg = str(exc)
        code, _, detail = msg.partition(":")
        ec = 3 if code in ("PY_TOO_OLD", "MISSING_FFMPEG") else 1
        _log_err(detail or msg)
        _emit_summary(_make_summary(status="error", exit_code=ec, error_code=code, input_path=str(input_path)), args.json_summary)
        return ec

    # Resolve credentials early so missing key fails fast before decoding large video.
    try:
        creds = gc.resolve_credentials()
    except gc.GroqClientError as exc:
        _log_err(exc.message)
        _emit_summary(_make_summary(status="error", exit_code=4, error_code=exc.code, input_path=str(input_path)), args.json_summary)
        return 4
    api_key = creds[0]

    # Probe media and re-check disk headroom with real duration.
    try:
        meta = ap.probe_media(input_path)
        env_info = preflight(input_path, cache_dir, estimated_dur_s=meta.duration)
    except ap.AudioPipelineError as exc:
        ec = 3 if exc.code == "MISSING_FFMPEG" else 1
        _log_err(exc.message, api_key)
        _emit_summary(_make_summary(status="error", exit_code=ec, error_code=exc.code, input_path=str(input_path)), args.json_summary)
        return ec
    except RuntimeError as exc:
        msg = str(exc)
        code, _, detail = msg.partition(":")
        _log_err(detail or msg, api_key)
        _emit_summary(_make_summary(status="error", exit_code=1, error_code=code, input_path=str(input_path)), args.json_summary)
        return 1

    params = {
        "model": gc.DEFAULT_MODEL,
        "language": args.language,
        "prompt": args.prompt,
        "silence_abs_floor": args.silence_abs_floor,
        "max_line_vw": args.max_line_vw,
    }
    job_key = compute_job_key(input_path, params)
    job_dir = cache_dir / job_key
    raw_dir = job_dir / "raw_chunks"
    chunks_dir = job_dir / "chunks"
    if not args.resume and job_dir.is_dir():
        shutil.rmtree(ap.fs_path(job_dir), ignore_errors=True)
    job_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)
    _set_private_mode(job_dir, is_dir=True)
    _set_private_mode(raw_dir, is_dir=True)

    warnings: list[str] = []
    manifest_path = job_dir / "manifest.json"
    existing_manifest: dict | None = None
    if args.resume and manifest_path.is_file():
        try:
            existing_manifest = load_manifest(job_dir)
        except (OSError, json.JSONDecodeError):
            existing_manifest = None

    try:
        base_wav = job_dir / "base.wav"
        if existing_manifest and "edl" in existing_manifest and "rms_profile" in existing_manifest and all(
            (raw_dir / f"chunk_{c['index']:04d}.json").is_file() for c in existing_manifest.get("chunks") or []
        ):
            # All chunks already cached; skip decode/RMS.
            edl = ap.EDLManifest.from_dict(existing_manifest["edl"])
            rms = list(existing_manifest["rms_profile"]["rms"])
            hop_s = float(existing_manifest["rms_profile"]["hop_s"])
            thr = float(existing_manifest["rms_profile"]["thr"])
            chunk_specs = [ap.ChunkSpec.from_dict(c) for c in existing_manifest["chunks"]]
            manifest = existing_manifest
        else:
            if not base_wav.is_file():
                ap.decode_base_wav(input_path, base_wav)
            rms, hop_s = ap.compute_rms_profile_streaming(base_wav)
            regions, thr = ap.detect_speech_regions(
                rms,
                hop_s,
                params={"abs_floor": args.silence_abs_floor},
            )
            edl = ap.build_edl(regions, meta.duration)

            if not edl.entries:
                warnings.append("ALL_SILENCE: No speech detected; wrote empty .srt and [] .words.json.")
                _log_err(f"WARNING: {warnings[-1]}")
                sf.write_srt([], srt_path)
                sf.write_words_json([], words_path)
                manifest = {
                    "job_key": job_key,
                    "schema_version": SCHEMA_VERSION,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "env": env_info,
                    "media": {
                        "input_path": str(input_path.resolve()),
                        "input_stem": input_path.stem,
                        "base_start_time": meta.start_time,
                        "duration_orig_s": meta.duration,
                        "sample_rate": ap.SAMPLE_RATE,
                    },
                    "params": params,
                    "locked_language": None if args.language == "auto" else args.language,
                    "edl": edl.to_dict(),
                    "rms_profile": {"hop_s": hop_s, "thr": round(thr, 3), "rms": [round(x, 1) for x in rms]},
                    "chunks": [],
                }
                save_manifest(job_dir, manifest)
                _cleanup_wav_files(job_dir, args.keep_cache)
                prune_cache_lru(cache_dir, keep=CACHE_LRU_KEEP, protect_dir=job_dir)
                _emit_summary(
                    _make_summary(
                        status="ok",
                        exit_code=0,
                        input_path=str(input_path),
                        srt_path=str(srt_path),
                        words_json_path=str(words_path),
                        job_dir=str(job_dir),
                        duration_orig_s=meta.duration,
                        duration_uploaded_s=0.0,
                        silence_trimmed_ratio=1.0,
                        warnings=warnings,
                    ),
                    args.json_summary,
                )
                return 0

            if edl.silence_trimmed_ratio > TRIM_WARN_RATIO:
                warnings.append(
                    f"HIGH_SILENCE_TRIM: {edl.silence_trimmed_ratio * 100.0:.1f}% trimmed (> 85%). "
                    "Verify soft speech was not clipped; lower --silence-abs-floor if needed."
                )
                _log_err(f"WARNING: {warnings[-1]}")

            # Over-quota gate MUST occur after silence detection (matches Mermaid flow).
            if edl.duration_packed_s > OVER_QUOTA_LIMIT_S and not args.allow_over_quota:
                msg = (
                    f"Voiced duration {edl.duration_packed_s:.1f} s exceeds 7,200 s hourly quota reference. "
                    "Pass --allow-over-quota to continue."
                )
                if sys.stdin.isatty() and not args.json_summary:
                    ans = _prompt_user_choice(msg + " Continue? [y/N]: ")
                    if ans.lower() not in ("y", "yes"):
                        _emit_summary(
                            _make_summary(
                                status="paused",
                                exit_code=8,
                                error_code="OVER_QUOTA_GATE",
                                input_path=str(input_path),
                                job_dir=str(job_dir),
                                duration_orig_s=meta.duration,
                                duration_uploaded_s=edl.duration_packed_s,
                                silence_trimmed_ratio=edl.silence_trimmed_ratio,
                                warnings=warnings,
                            ),
                            args.json_summary,
                        )
                        return 8
                else:
                    _log_err(msg)
                    _emit_summary(
                        _make_summary(
                            status="paused",
                            exit_code=8,
                            error_code="OVER_QUOTA_GATE",
                            input_path=str(input_path),
                            job_dir=str(job_dir),
                            duration_orig_s=meta.duration,
                            duration_uploaded_s=edl.duration_packed_s,
                            silence_trimmed_ratio=edl.silence_trimmed_ratio,
                            warnings=warnings,
                        ),
                        args.json_summary,
                    )
                    return 8

            chunk_specs = ap.slice_chunks(base_wav, edl, chunks_dir, rms=rms, hop_s=hop_s, thr=thr)
            manifest = {
                "job_key": job_key,
                "schema_version": SCHEMA_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "env": env_info,
                "media": {
                    "input_path": str(input_path.resolve()),
                    "input_stem": input_path.stem,
                    "base_start_time": meta.start_time,
                    "duration_orig_s": meta.duration,
                    "sample_rate": ap.SAMPLE_RATE,
                },
                "params": params,
                "locked_language": None if args.language == "auto" else args.language,
                "edl": edl.to_dict(),
                "rms_profile": {"hop_s": hop_s, "thr": round(thr, 3), "rms": [round(x, 1) for x in rms]},
                "chunks": [
                    {**spec.to_dict(), "status": "pending", "x_groq_id": None, "language": None, "ratelimit_headers": {}}
                    for spec in chunk_specs
                ],
            }
            if existing_manifest and existing_manifest.get("locked_language"):
                manifest["locked_language"] = existing_manifest["locked_language"]
            save_manifest(job_dir, manifest)

        locked_lang: str | None = manifest.get("locked_language")
        if locked_lang and locked_lang.lower() == "auto":
            locked_lang = None

        chunk_resps: list[dict] = []
        cached_count = 0

        for idx, spec in enumerate(chunk_specs):
            raw_chunk_path = raw_dir / f"chunk_{spec.index:04d}.json"
            if args.resume and raw_chunk_path.is_file():
                cached_json = json.loads(raw_chunk_path.read_text(encoding="utf-8"))
                norm = gc.normalize_response(cached_json)
                chunk_resps.append(cached_json)
                cached_count += 1
                if locked_lang is None and norm.text.strip() != "" and norm.language:
                    locked_lang = norm.language
                    manifest["locked_language"] = locked_lang
                    save_manifest(job_dir, manifest)
                continue

            chunk_wav = Path(spec.path) if spec.path else (chunks_dir / spec.filename)
            if not chunk_wav.is_file():
                if not base_wav.is_file():
                    ap.decode_base_wav(input_path, base_wav)
                chunk_specs = ap.slice_chunks(base_wav, edl, chunks_dir, rms=rms, hop_s=hop_s, thr=thr)
                chunk_wav = chunks_dir / spec.filename
            active_spec = chunk_specs[idx] if idx < len(chunk_specs) else spec

            req_lang = locked_lang if locked_lang else None
            norm = gc.transcribe_chunk(chunk_wav, creds, language=req_lang, prompt=args.prompt)
            atomic_write_json(raw_chunk_path, norm.raw, private=True)
            chunk_resps.append(norm.raw)

            manifest["chunks"][idx].update(
                {
                    "status": "done",
                    "bytes_size": active_spec.bytes_size,
                    "x_groq_id": norm.x_groq_id,
                    "language": norm.language,
                    "ratelimit_headers": norm.ratelimit_headers,
                }
            )
            if locked_lang is None and norm.text.strip() != "":
                if norm.language:
                    locked_lang = norm.language
                    manifest["locked_language"] = locked_lang
                else:
                    save_manifest(job_dir, manifest)
                    msg = (
                        f"Could not resolve language from chunk {spec.index} "
                        f"(raw={norm.raw_language!r}). Re-run with explicit --language <code>."
                    )
                    if sys.stdin.isatty() and not args.json_summary:
                        ans = _prompt_user_choice(msg + " Enter ISO-639-1 code (empty to abort): ")
                        if ans:
                            locked_lang = ans.lower()
                            manifest["locked_language"] = locked_lang
                        else:
                            _emit_summary(
                                _make_summary(
                                    status="paused",
                                    exit_code=8,
                                    error_code="LANGUAGE_UNRESOLVED",
                                    input_path=str(input_path),
                                    job_dir=str(job_dir),
                                    chunks_total=len(chunk_specs),
                                    chunks_cached=cached_count + 1,
                                    warnings=warnings,
                                ),
                                args.json_summary,
                            )
                            return 8
                    else:
                        _log_err(msg)
                        _emit_summary(
                            _make_summary(
                                status="paused",
                                exit_code=8,
                                error_code="LANGUAGE_UNRESOLVED",
                                input_path=str(input_path),
                                job_dir=str(job_dir),
                                chunks_total=len(chunk_specs),
                                chunks_cached=cached_count + 1,
                                warnings=warnings,
                            ),
                            args.json_summary,
                        )
                        return 8
            save_manifest(job_dir, manifest)

        raw_n, dropped, cues_out = _run_postprocess(
            chunk_resps=chunk_resps,
            chunk_specs=chunk_specs,
            edl=edl,
            base_start_time=meta.start_time,
            rms=rms,
            hop_s=hop_s,
            thr=thr,
            language=locked_lang,
            explicit_prompt=args.prompt,
            max_line_vw=args.max_line_vw,
            no_hallucination_filter=args.no_hallucination_filter,
            srt_path=srt_path,
            words_json_path=words_path,
            debug_dir=args.debug_dir,
            manifest=manifest,
            warnings=warnings,
        )
        for w in warnings:
            _log_err(f"WARNING: {w}", api_key)

        _cleanup_wav_files(job_dir, args.keep_cache)
        prune_cache_lru(cache_dir, keep=CACHE_LRU_KEEP, protect_dir=job_dir)

        summary = _make_summary(
            status="ok",
            exit_code=0,
            input_path=str(input_path),
            srt_path=str(srt_path),
            words_json_path=str(words_path),
            job_dir=str(job_dir),
            language=locked_lang,
            duration_orig_s=meta.duration,
            duration_uploaded_s=edl.duration_packed_s,
            silence_trimmed_ratio=edl.silence_trimmed_ratio,
            chunks_total=len(chunk_specs),
            chunks_cached=cached_count,
            raw_segments=raw_n,
            dropped_segments=dropped,
            cues_out=cues_out,
            warnings=warnings,
        )
        _emit_summary(summary, args.json_summary)
        return 0

    except gc.GroqClientError as exc:
        _log_err(f"{exc.code}: {exc.message}", api_key)
        if exc.code == "AUTH_ERROR":
            ec = 4
        elif exc.code == "QUOTA_EXHAUSTED":
            ec = 5
            _log_err(f"Checkpoint saved in {job_dir}; re-run after cooldown to resume.", api_key)
        elif exc.code in ("MISSING_WORDS_FIELD", "INVALID_RESPONSE"):
            ec = 7
        else:
            ec = 1
        _emit_summary(
            _make_summary(
                status="error",
                exit_code=ec,
                error_code=exc.code,
                input_path=str(input_path),
                job_dir=str(job_dir),
                warnings=warnings,
            ),
            args.json_summary,
        )
        return ec
    except ap.AudioPipelineError as exc:
        ec = 3 if exc.code == "MISSING_FFMPEG" else 1
        _log_err(f"{exc.code}: {exc.message}", api_key)
        _emit_summary(
            _make_summary(
                status="error",
                exit_code=ec,
                error_code=exc.code,
                input_path=str(input_path),
                job_dir=str(job_dir),
                warnings=warnings,
            ),
            args.json_summary,
        )
        return ec
    except Exception as exc:  # pragma: no cover - defensive top-level redaction
        _log_err(f"UNEXPECTED_ERROR: {exc}", api_key)
        _emit_summary(
            _make_summary(
                status="error",
                exit_code=1,
                error_code="UNEXPECTED_ERROR",
                input_path=str(input_path),
                job_dir=str(job_dir),
                warnings=warnings,
            ),
            args.json_summary,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
