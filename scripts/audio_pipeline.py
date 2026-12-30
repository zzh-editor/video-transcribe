"""Streaming audio probing, bandpass RMS silence detection, EDL packing, and chunk slicing.

Uses only Python 3.10+ stdlib plus system ffmpeg/ffprobe.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import threading
import wave

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
BYTES_PER_SECOND = SAMPLE_RATE * SAMPLE_WIDTH
WAV_HEADER_BUDGET = 4096

DEFAULT_FRAME_MS = 20
DEFAULT_NOISE_PCT = 5
DEFAULT_PEAK_PCT = 95
DEFAULT_ABS_FLOOR = 500.0
DEFAULT_ONSET_MUL = 1.0
DEFAULT_HOLD_MUL = 0.7
DEFAULT_HANGOVER_S = 0.20
DEFAULT_MIN_SPEECH_S = 0.15
DEFAULT_MERGE_GAP_S = 1.50
DEFAULT_HEAD_S = 0.18
DEFAULT_TAIL_S = 0.22
DEFAULT_PAD_S = 0.60
DEFAULT_MAX_CHUNK_S = 720.0
DEFAULT_MAX_BYTES = 24_000_000
DEFAULT_MIN_TAIL_MERGE_S = 15.0
DEFAULT_OVERLAP_FALLBACK_S = 4.0
DEFAULT_STRETCH_CLAMP_S = 1.20
DEFAULT_MIN_WORD_DUR_S = 0.01


class AudioPipelineError(RuntimeError):
    """Structured error raised by media/audio pipeline steps."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class MediaMeta:
    """Metadata of the primary audio stream."""

    path: str
    stream_index: int
    codec_name: str
    sample_rate: int
    channels: int
    start_time: float
    duration: float


@dataclass
class EDLEntry:
    """Mapping between packed timeline samples and original audio samples."""

    orig_start_sample: int
    orig_end_sample: int
    packed_start_sample: int
    packed_end_sample: int
    pad_after_samples: int

    @property
    def orig_start(self) -> float:
        return self.orig_start_sample / SAMPLE_RATE

    @property
    def orig_end(self) -> float:
        return self.orig_end_sample / SAMPLE_RATE

    @property
    def packed_start(self) -> float:
        return self.packed_start_sample / SAMPLE_RATE

    @property
    def packed_end(self) -> float:
        return self.packed_end_sample / SAMPLE_RATE

    @property
    def pad_after_s(self) -> float:
        return self.pad_after_samples / SAMPLE_RATE

    def to_dict(self) -> dict:
        return {
            "orig_start_sample": self.orig_start_sample,
            "orig_end_sample": self.orig_end_sample,
            "packed_start_sample": self.packed_start_sample,
            "packed_end_sample": self.packed_end_sample,
            "pad_after_samples": self.pad_after_samples,
            "orig_start": round(self.orig_start, 6),
            "orig_end": round(self.orig_end, 6),
            "packed_start": round(self.packed_start, 6),
            "packed_end": round(self.packed_end, 6),
            "pad_after_s": round(self.pad_after_s, 6),
        }

    @classmethod
    def from_dict(cls, data: dict) -> EDLEntry:
        return cls(
            orig_start_sample=int(data["orig_start_sample"]),
            orig_end_sample=int(data["orig_end_sample"]),
            packed_start_sample=int(data["packed_start_sample"]),
            packed_end_sample=int(data["packed_end_sample"]),
            pad_after_samples=int(data["pad_after_samples"]),
        )


@dataclass
class EDLManifest:
    """Complete edit decision list for silence-packed audio."""

    sample_rate: int
    total_orig_samples: int
    total_packed_samples: int
    entries: list[EDLEntry] = field(default_factory=list)
    hard_break_orig_s: list[float] = field(default_factory=list)

    @property
    def duration_orig_s(self) -> float:
        return self.total_orig_samples / self.sample_rate

    @property
    def duration_packed_s(self) -> float:
        return self.total_packed_samples / self.sample_rate

    @property
    def silence_trimmed_ratio(self) -> float:
        if self.total_orig_samples <= 0:
            return 0.0
        voiced = sum(e.orig_end_sample - e.orig_start_sample for e in self.entries)
        return max(0.0, min(1.0, 1.0 - voiced / self.total_orig_samples))

    def to_dict(self) -> dict:
        return {
            "sample_rate": self.sample_rate,
            "total_orig_samples": self.total_orig_samples,
            "total_packed_samples": self.total_packed_samples,
            "entries": [e.to_dict() for e in self.entries],
            "hard_break_orig_s": [round(t, 6) for t in self.hard_break_orig_s],
        }

    @classmethod
    def from_dict(cls, data: dict) -> EDLManifest:
        return cls(
            sample_rate=int(data.get("sample_rate", SAMPLE_RATE)),
            total_orig_samples=int(data["total_orig_samples"]),
            total_packed_samples=int(data["total_packed_samples"]),
            entries=[EDLEntry.from_dict(e) for e in data.get("entries", [])],
            hard_break_orig_s=[float(t) for t in data.get("hard_break_orig_s", [])],
        )


@dataclass
class ChunkSpec:
    """Slice specification on the packed timeline."""

    index: int
    filename: str
    packed_start_sample: int
    packed_end_sample: int
    overlap_fallback: bool
    trim_start_packed: float
    trim_end_packed: float
    bytes_size: int = 0
    path: str = ""

    @property
    def packed_start(self) -> float:
        return self.packed_start_sample / SAMPLE_RATE

    @property
    def packed_end(self) -> float:
        return self.packed_end_sample / SAMPLE_RATE

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "filename": self.filename,
            "packed_start_sample": self.packed_start_sample,
            "packed_end_sample": self.packed_end_sample,
            "packed_start": round(self.packed_start, 6),
            "packed_end": round(self.packed_end, 6),
            "overlap_fallback": self.overlap_fallback,
            "trim_start_packed": round(self.trim_start_packed, 6),
            "trim_end_packed": round(self.trim_end_packed, 6),
            "bytes_size": self.bytes_size,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ChunkSpec:
        return cls(
            index=int(data["index"]),
            filename=str(data["filename"]),
            packed_start_sample=int(data["packed_start_sample"]),
            packed_end_sample=int(data["packed_end_sample"]),
            overlap_fallback=bool(data.get("overlap_fallback", False)),
            trim_start_packed=float(data["trim_start_packed"]),
            trim_end_packed=float(data["trim_end_packed"]),
            bytes_size=int(data.get("bytes_size", 0)),
            path=str(data.get("path", "")),
        )


def fs_path(path: Path) -> str:
    """Return a filesystem path string with Windows extended-length prefix if needed."""
    abs_str = os.path.abspath(str(path))
    if os.name == "nt" and len(abs_str) >= 240 and not abs_str.startswith("\\\\?\\"):
        if abs_str.startswith("\\\\"):
            return "\\\\?\\UNC\\" + abs_str[2:]
        return "\\\\?\\" + abs_str
    return abs_str


def _safe_float(value: object, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, str) and value.strip().upper() in ("", "N/A", "NAN", "INF", "-INF"):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return parsed


def _run_ff_cmd(cmd_builder) -> subprocess.CompletedProcess[str]:
    candidates = [False, True] if os.name == "nt" else [False]
    last_err: subprocess.CompletedProcess[str] | None = None
    for use_ext in candidates:
        cmd = cmd_builder(use_ext)
        try:
            res = subprocess.run(
                cmd,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError as exc:
            raise AudioPipelineError("MISSING_FFMPEG", f"Required tool not found: {cmd[0]}") from exc
        if res.returncode == 0:
            return res
        last_err = res
        if not use_ext:
            # Retry with extended path only when path length might be involved.
            if not any(len(os.path.abspath(str(a))) >= 240 for a in cmd if isinstance(a, str) and os.sep in a):
                break
    stderr_msg = (last_err.stderr if last_err else "").strip()[:400]
    raise AudioPipelineError("FFMPEG_FAILED", stderr_msg or "ffmpeg/ffprobe failed")


def probe_media(path: Path) -> MediaMeta:
    """Inspect media container and return primary audio stream metadata."""
    p = Path(path)
    if not p.is_file():
        raise AudioPipelineError("INPUT_NOT_FOUND", f"Media file not found: {p}")

    def _build_cmd(use_ext: bool) -> list[str]:
        target = fs_path(p) if use_ext else str(p)
        return [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration,start_time",
            "-show_entries",
            "stream=index,codec_type,codec_name,sample_rate,channels,start_time,duration",
            "-of",
            "json",
            target,
        ]

    res = _run_ff_cmd(_build_cmd)
    try:
        info = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise AudioPipelineError("FFPROBE_INVALID_JSON", f"Failed to parse ffprobe output: {exc}") from exc

    streams = info.get("streams") or []
    audio_stream = None
    for st in streams:
        if st.get("codec_type") == "audio":
            audio_stream = st
            break
    if audio_stream is None:
        raise AudioPipelineError("NO_AUDIO_STREAM", f"No audio stream found in: {p}")

    fmt = info.get("format") or {}
    start_raw = audio_stream.get("start_time")
    if start_raw is None or str(start_raw).strip().upper() == "N/A":
        start_raw = fmt.get("start_time")
    start_time = _safe_float(start_raw, 0.0)
    if start_time < 0.0:
        start_time = 0.0

    dur_raw = audio_stream.get("duration")
    duration = _safe_float(dur_raw, -1.0)
    if duration <= 0.0:
        duration = _safe_float(fmt.get("duration"), 0.0)

    return MediaMeta(
        path=str(p),
        stream_index=int(audio_stream.get("index", 0)),
        codec_name=str(audio_stream.get("codec_name", "")),
        sample_rate=int(_safe_float(audio_stream.get("sample_rate"), SAMPLE_RATE)),
        channels=int(_safe_float(audio_stream.get("channels"), 1)),
        start_time=start_time,
        duration=max(0.0, duration),
    )


def decode_base_wav(src: Path, dst: Path) -> Path:
    """Decode primary audio stream once to 16 kHz mono 16-bit PCM WAV."""
    src_p = Path(src)
    dst_p = Path(dst)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = dst_p.with_suffix(dst_p.suffix + ".tmp")

    def _build_cmd(use_ext: bool) -> list[str]:
        s = fs_path(src_p) if use_ext else str(src_p)
        d = fs_path(tmp_p) if use_ext else str(tmp_p)
        return [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-i",
            s,
            "-map",
            "0:a:0",
            "-vn",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            "-f",
            "wav",
            d,
        ]

    try:
        _run_ff_cmd(_build_cmd)
        os.replace(fs_path(tmp_p), fs_path(dst_p))
    except Exception:
        if tmp_p.exists():
            try:
                tmp_p.unlink()
            except OSError:
                pass
        raise
    return dst_p


def compute_rms_profile_streaming(base_wav: Path, frame_ms: int = DEFAULT_FRAME_MS) -> tuple[list[float], float]:
    """Stream bandpass-filtered PCM (200-3400 Hz) via ffmpeg pipe:1 and compute per-frame RMS."""
    if frame_ms <= 0:
        raise ValueError("frame_ms must be > 0")
    frame_samples = max(1, int(SAMPLE_RATE * frame_ms / 1000))
    frame_bytes = frame_samples * SAMPLE_WIDTH
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-i",
        fs_path(Path(base_wav)),
        "-af",
        "highpass=f=200,lowpass=f=3400",
        "-f",
        "s16le",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "pipe:1",
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise AudioPipelineError("MISSING_FFMPEG", "Required tool not found: ffmpeg") from exc

    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            chunk = proc.stderr.read(4096)
            if not chunk:
                break
            stderr_chunks.append(chunk)

    drain_thread = threading.Thread(target=_drain_stderr, daemon=True)
    drain_thread.start()

    rms_vals: list[float] = []
    buf = bytearray()
    assert proc.stdout is not None
    try:
        while True:
            data = proc.stdout.read(65536)
            if not data:
                break
            buf.extend(data)
            usable = (len(buf) // frame_bytes) * frame_bytes
            if usable:
                with memoryview(buf) as view:
                    for offset in range(0, usable, frame_bytes):
                        samples = struct.unpack_from(f"<{frame_samples}h", view, offset)
                        mean_sq = sum(s * s for s in samples) / frame_samples
                        rms_vals.append(math.sqrt(mean_sq))
                del buf[:usable]
        # Process tail frame if at least one full sample remains.
        rem_samples = len(buf) // SAMPLE_WIDTH
        if rem_samples > 0:
            samples = struct.unpack_from(f"<{rem_samples}h", buf, 0)
            mean_sq = sum(s * s for s in samples) / rem_samples
            rms_vals.append(math.sqrt(mean_sq))
    finally:
        proc.stdout.close()
        drain_thread.join(timeout=10)
        if proc.stderr is not None:
            proc.stderr.close()
        rc = proc.wait()

    if rc != 0:
        msg = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()[:400]
        raise AudioPipelineError("FFMPEG_BANDPASS_FAILED", msg or f"ffmpeg pipe exited with {rc}")

    return rms_vals, frame_ms / 1000.0


def _percentile(ordered: list[float], pct: float) -> float:
    if not ordered:
        return 0.0
    pos = max(0, min(len(ordered) - 1, int(len(ordered) * pct / 100.0)))
    return ordered[pos]


def _median_smooth(values: list[float], k: int = 3) -> list[float]:
    if k <= 1 or len(values) <= 2:
        return list(values)
    half = k // 2
    out: list[float] = []
    n = len(values)
    for i in range(n):
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        win = sorted(values[lo:hi])
        out.append(win[len(win) // 2])
    return out


def compute_energy_threshold(
    rms: list[float],
    *,
    noise_pct: float = DEFAULT_NOISE_PCT,
    peak_pct: float = DEFAULT_PEAK_PCT,
    abs_floor: float = DEFAULT_ABS_FLOOR,
) -> float:
    """Compute whole-file adaptive speech threshold matching legacy _AudioEnergy._threshold.

    Caps noise*3.0 at peak*0.50 when peak is clearly above abs_floor (> 2x), preventing
    continuous high-duty-cycle speech (>95% active) from raising the threshold above itself.
    """
    if not rms:
        return float(abs_floor)
    ordered = sorted(rms)
    noise = _percentile(ordered, noise_pct)
    peak = _percentile(ordered, peak_pct)
    floor = float(abs_floor)
    thr = max(noise * 3.0, floor, peak * 0.10)
    if peak > floor * 2.0:
        thr = min(thr, peak * 0.50)
    return thr


def detect_speech_regions(
    rms: list[float],
    hop_s: float,
    params: dict | None = None,
) -> tuple[list[tuple[float, float]], float]:
    """Detect speech intervals with median smoothing, hysteresis, hangover, and click rejection."""
    cfg = params or {}
    abs_floor = float(cfg.get("abs_floor", DEFAULT_ABS_FLOOR))
    noise_pct = float(cfg.get("noise_pct", DEFAULT_NOISE_PCT))
    peak_pct = float(cfg.get("peak_pct", DEFAULT_PEAK_PCT))
    onset_mul = float(cfg.get("onset_mul", DEFAULT_ONSET_MUL))
    hold_mul = float(cfg.get("hold_mul", DEFAULT_HOLD_MUL))
    hangover_s = float(cfg.get("hangover_s", DEFAULT_HANGOVER_S))
    min_speech_s = float(cfg.get("min_speech_s", DEFAULT_MIN_SPEECH_S))
    merge_gap_s = float(cfg.get("merge_gap_s", DEFAULT_MERGE_GAP_S))
    median_k = int(cfg.get("median_k", 3))

    if not rms or hop_s <= 0:
        return [], abs_floor

    smoothed = _median_smooth(rms, k=median_k)
    thr = compute_energy_threshold(smoothed, noise_pct=noise_pct, peak_pct=peak_pct, abs_floor=abs_floor)
    onset_thr = thr * onset_mul
    hold_thr = thr * hold_mul
    hangover_frames = max(0, int(round(hangover_s / hop_s)))

    raw_regions: list[tuple[float, float]] = []
    in_speech = False
    start_idx = 0
    last_active_idx = 0
    silent_run = 0

    for i, val in enumerate(smoothed):
        if not in_speech:
            if val >= onset_thr:
                in_speech = True
                start_idx = i
                last_active_idx = i
                silent_run = 0
        else:
            if val >= hold_thr:
                last_active_idx = i
                silent_run = 0
            else:
                silent_run += 1
                if silent_run > hangover_frames:
                    # Reject transient clicks using pre-hangover active span.
                    active_span_s = (last_active_idx + 1 - start_idx) * hop_s
                    if active_span_s >= min_speech_s - 1e-9:
                        end_idx = min(len(smoothed), last_active_idx + 1 + hangover_frames)
                        raw_regions.append((start_idx * hop_s, end_idx * hop_s))
                    in_speech = False
                    silent_run = 0

    if in_speech:
        active_span_s = (last_active_idx + 1 - start_idx) * hop_s
        if active_span_s >= min_speech_s - 1e-9:
            end_idx = min(len(smoothed), last_active_idx + 1 + hangover_frames)
            raw_regions.append((start_idx * hop_s, end_idx * hop_s))

    if not raw_regions:
        return [], thr

    merged: list[tuple[float, float]] = [raw_regions[0]]
    for s, e in raw_regions[1:]:
        ps, pe = merged[-1]
        if s - pe < merge_gap_s:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged, thr


def build_edl(
    regions: list[tuple[float, float]],
    total_dur_s: float,
    params: dict | None = None,
) -> EDLManifest:
    """Build sample-accurate Edit Decision List without writing intermediate packed WAV."""
    cfg = params or {}
    head_s = float(cfg.get("head_s", DEFAULT_HEAD_S))
    tail_s = float(cfg.get("tail_s", DEFAULT_TAIL_S))
    pad_s = float(cfg.get("pad_s", DEFAULT_PAD_S))

    total_samples = max(0, int(round(total_dur_s * SAMPLE_RATE)))
    if not regions or total_samples == 0:
        return EDLManifest(
            sample_rate=SAMPLE_RATE,
            total_orig_samples=total_samples,
            total_packed_samples=0,
            entries=[],
            hard_break_orig_s=[],
        )

    head_samples = int(round(head_s * SAMPLE_RATE))
    tail_samples = int(round(tail_s * SAMPLE_RATE))
    pad_samples = int(round(pad_s * SAMPLE_RATE))

    expanded: list[tuple[int, int]] = []
    for rs, re_ in regions:
        s = max(0, int(round(rs * SAMPLE_RATE)) - head_samples)
        e = min(total_samples, int(round(re_ * SAMPLE_RATE)) + tail_samples)
        if e > s:
            expanded.append((s, e))
    if not expanded:
        return EDLManifest(
            sample_rate=SAMPLE_RATE,
            total_orig_samples=total_samples,
            total_packed_samples=0,
            entries=[],
            hard_break_orig_s=[],
        )

    expanded.sort()
    merged: list[tuple[int, int]] = [expanded[0]]
    for s, e in expanded[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))

    entries: list[EDLEntry] = []
    hard_breaks: list[float] = []
    packed_cursor = 0
    for idx, (s, e) in enumerate(merged):
        if idx > 0:
            prev_e = merged[idx - 1][1]
            hard_breaks.append(((prev_e + s) / 2.0) / SAMPLE_RATE)
        p_after = pad_samples if idx < len(merged) - 1 else 0
        dur_samples = e - s
        entries.append(
            EDLEntry(
                orig_start_sample=s,
                orig_end_sample=e,
                packed_start_sample=packed_cursor,
                packed_end_sample=packed_cursor + dur_samples,
                pad_after_samples=p_after,
            )
        )
        packed_cursor += dur_samples + p_after

    return EDLManifest(
        sample_rate=SAMPLE_RATE,
        total_orig_samples=total_samples,
        total_packed_samples=packed_cursor,
        entries=entries,
        hard_break_orig_s=hard_breaks,
    )


def _find_low_energy_cut_sample(
    edl: EDLManifest,
    lo_packed: int,
    hi_packed: int,
    rms: list[float] | None,
    hop_s: float,
    thr: float,
) -> int | None:
    """Find midpoint of a low-energy valley (>= 0.20 s below 0.7 * thr) inside [lo_packed, hi_packed]."""
    if not rms or hop_s <= 0:
        return None
    hold_thr = thr * DEFAULT_HOLD_MUL
    min_run = max(1, int(round(0.20 / hop_s)))

    best_sample: int | None = None
    for entry in edl.entries:
        ov_lo = max(lo_packed, entry.packed_start_sample)
        ov_hi = min(hi_packed, entry.packed_end_sample)
        if ov_hi <= ov_lo:
            continue
        orig_lo_s = (entry.orig_start_sample + (ov_lo - entry.packed_start_sample)) / SAMPLE_RATE
        orig_hi_s = (entry.orig_start_sample + (ov_hi - entry.packed_start_sample)) / SAMPLE_RATE
        i_lo = max(0, int(math.floor(orig_lo_s / hop_s)))
        i_hi = min(len(rms), int(math.ceil(orig_hi_s / hop_s)))
        run_start: int | None = None
        for idx in range(i_lo, i_hi + 1):
            is_low = idx < i_hi and rms[idx] < hold_thr
            if is_low:
                if run_start is None:
                    run_start = idx
            else:
                if run_start is not None and (idx - run_start) >= min_run:
                    mid_s = ((run_start + idx) / 2.0) * hop_s
                    mid_orig = int(round(mid_s * SAMPLE_RATE))
                    if entry.orig_start_sample <= mid_orig <= entry.orig_end_sample:
                        mid_packed = entry.packed_start_sample + (mid_orig - entry.orig_start_sample)
                        if lo_packed <= mid_packed <= hi_packed:
                            best_sample = mid_packed
                run_start = None
    return best_sample


def _write_packed_slice(
    src_wf: wave.Wave_read,
    edl: EDLManifest,
    slice_start: int,
    slice_end: int,
    dst_path: Path,
) -> int:
    """Stream samples in [slice_start, slice_end) from base.wav with zero-fill pads to dst_path."""
    tmp_path = dst_path.with_suffix(dst_path.suffix + ".tmp")
    zero_block = b"\x00\x00" * 16000
    try:
        with wave.open(fs_path(tmp_path), "wb") as out_wf:
            out_wf.setnchannels(1)
            out_wf.setsampwidth(SAMPLE_WIDTH)
            out_wf.setframerate(SAMPLE_RATE)

            for entry in edl.entries:
                # Voiced portion overlap
                v_lo = max(slice_start, entry.packed_start_sample)
                v_hi = min(slice_end, entry.packed_end_sample)
                if v_hi > v_lo:
                    orig_start = entry.orig_start_sample + (v_lo - entry.packed_start_sample)
                    remaining = v_hi - v_lo
                    src_wf.setpos(orig_start)
                    while remaining > 0:
                        take = min(remaining, 32000)
                        frames = src_wf.readframes(take)
                        if not frames:
                            # Pad if source WAV ended slightly short of quantized sample.
                            out_wf.writeframesraw(b"\x00\x00" * remaining)
                            break
                        got = len(frames) // SAMPLE_WIDTH
                        out_wf.writeframesraw(frames)
                        remaining -= got

                # Trailing zero-pad overlap
                if entry.pad_after_samples > 0:
                    p_start = entry.packed_end_sample
                    p_end = p_start + entry.pad_after_samples
                    ov_lo = max(slice_start, p_start)
                    ov_hi = min(slice_end, p_end)
                    if ov_hi > ov_lo:
                        rem = ov_hi - ov_lo
                        while rem > 0:
                            take = min(rem, 16000)
                            out_wf.writeframesraw(zero_block[: take * SAMPLE_WIDTH])
                            rem -= take

                if entry.packed_end_sample + entry.pad_after_samples >= slice_end:
                    break

            out_wf.writeframes(b"")
        os.replace(fs_path(tmp_path), fs_path(dst_path))
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return dst_path.stat().st_size


def slice_chunks(
    base_wav: Path,
    edl: EDLManifest,
    out_dir: Path,
    max_chunk_s: float = DEFAULT_MAX_CHUNK_S,
    max_bytes: int = DEFAULT_MAX_BYTES,
    *,
    rms: list[float] | None = None,
    hop_s: float = 0.02,
    thr: float = DEFAULT_ABS_FLOOR,
    min_tail_merge_s: float = DEFAULT_MIN_TAIL_MERGE_S,
    overlap_fallback_s: float = DEFAULT_OVERLAP_FALLBACK_S,
) -> list[ChunkSpec]:
    """Slice packed timeline directly from base.wav into WAV chunks respecting duration & byte limits."""
    if not edl.entries or edl.total_packed_samples <= 0:
        return []

    max_s_by_bytes = max(10.0, (max_bytes - WAV_HEADER_BUDGET) / BYTES_PER_SECOND)
    eff_max_s = min(max_chunk_s, max_s_by_bytes)
    eff_max_samples = max(1, int(math.floor(eff_max_s * SAMPLE_RATE)))
    min_tail_samples = int(round(min_tail_merge_s * SAMPLE_RATE))
    overlap_samples = min(eff_max_samples // 4, int(round(overlap_fallback_s * SAMPLE_RATE)))

    pad_midpoints = [
        e.packed_end_sample + e.pad_after_samples // 2
        for e in edl.entries
        if e.pad_after_samples > 0
    ]

    # Each plan tuple: [start, end, overlap_fallback, trim_start_sample, trim_end_sample]
    plan: list[list[object]] = []
    cursor = 0
    cursor_trim_start = 0
    total = edl.total_packed_samples

    while cursor < total:
        if total - cursor <= eff_max_samples:
            plan.append([cursor, total, False, cursor_trim_start, total])
            break

        limit = cursor + eff_max_samples
        # 1. Prefer splitting at midpoint of a zero-pad silence gap.
        candidates = [m for m in pad_midpoints if cursor < m <= limit]
        if candidates:
            cut = candidates[-1]
            plan.append([cursor, cut, False, cursor_trim_start, cut])
            cursor = cut
            cursor_trim_start = cut
            continue

        # 2. Fallback to low-energy valley inside the second half of the window.
        valley_lo = cursor + max(1, eff_max_samples // 2)
        valley = _find_low_energy_cut_sample(edl, valley_lo, limit, rms, hop_s, thr)
        if valley is not None and valley > cursor:
            plan.append([cursor, valley, False, cursor_trim_start, valley])
            cursor = valley
            cursor_trim_start = valley
            continue

        # 3. Last resort: fixed overlap with midpoint trimming.
        cut = limit
        ov_start = max(cursor + 1, cut - overlap_samples)
        ov_mid = (ov_start + cut) // 2
        plan.append([cursor, cut, True, cursor_trim_start, ov_mid])
        cursor = ov_start
        cursor_trim_start = ov_mid

    # Merge short tail chunk into previous when within dual limit and no overlap split involved.
    if len(plan) >= 2:
        last_s, last_e, last_ov, _, last_te = plan[-1]
        prev_s, prev_e, prev_ov, prev_ts, _ = plan[-2]
        assert isinstance(last_s, int) and isinstance(last_e, int) and isinstance(prev_s, int)
        if (
            not last_ov
            and not prev_ov
            and (last_e - last_s) < min_tail_samples
            and (last_e - prev_s) <= eff_max_samples
        ):
            plan[-2] = [prev_s, last_e, False, prev_ts, last_te]
            plan.pop()

    out_dir_p = Path(out_dir)
    out_dir_p.mkdir(parents=True, exist_ok=True)
    specs: list[ChunkSpec] = []

    with wave.open(fs_path(Path(base_wav)), "rb") as src_wf:
        if src_wf.getnchannels() != 1 or src_wf.getsampwidth() != SAMPLE_WIDTH or src_wf.getframerate() != SAMPLE_RATE:
            raise AudioPipelineError(
                "INVALID_BASE_WAV",
                "base.wav must be 16 kHz mono 16-bit PCM WAV",
            )
        for idx, item in enumerate(plan):
            s = int(item[0])
            e = int(item[1])
            ov = bool(item[2])
            ts = int(item[3])
            te = int(item[4])
            filename = f"chunk_{idx:04d}.wav"
            dst_path = out_dir_p / filename
            size_b = _write_packed_slice(src_wf, edl, s, e, dst_path)
            if size_b > max_bytes:
                raise AudioPipelineError(
                    "CHUNK_TOO_LARGE",
                    f"{filename} is {size_b} bytes (limit {max_bytes})",
                )
            specs.append(
                ChunkSpec(
                    index=idx,
                    filename=filename,
                    packed_start_sample=s,
                    packed_end_sample=e,
                    overlap_fallback=ov,
                    trim_start_packed=ts / SAMPLE_RATE,
                    trim_end_packed=te / SAMPLE_RATE,
                    bytes_size=size_b,
                    path=str(dst_path),
                )
            )
    return specs


def clamp_stretched_words(
    words: list[dict],
    edl: EDLManifest,
    rms: list[float],
    hop_s: float,
    thr: float,
    *,
    stretch_clamp_s: float = DEFAULT_STRETCH_CLAMP_S,
    min_word_dur_s: float = DEFAULT_MIN_WORD_DUR_S,
    audit: list[dict] | None = None,
) -> list[dict]:
    """Clamp only words stretched >= 1.20 s across a >= 0.40 s silence valley."""
    if not words or not rms or hop_s <= 0:
        return [dict(w) for w in words]

    _ = edl  # Unused; retained for call-signature compatibility.
    hold_thr = thr * DEFAULT_HOLD_MUL
    min_valley_frames = max(1, int(round(0.40 / hop_s)))
    out: list[dict] = []
    prev_end = 0.0

    for w in words:
        item = dict(w)
        ws = float(item.get("start", 0.0))
        we = float(item.get("end", ws))
        dur = we - ws
        if dur >= stretch_clamp_s:
            i_lo = max(0, int(math.floor(ws / hop_s)))
            i_hi = min(len(rms), int(math.ceil(we / hop_s)))
            # Detect internal silence valley >= 0.40 s.
            max_sil = 0
            cur_sil = 0
            first_active: int | None = None
            last_active: int | None = None
            for i in range(i_lo, i_hi):
                if rms[i] >= hold_thr:
                    if first_active is None:
                        first_active = i
                    last_active = i
                    cur_sil = 0
                else:
                    cur_sil += 1
                    if cur_sil > max_sil:
                        max_sil = cur_sil
            if first_active is not None and last_active is not None and max_sil >= min_valley_frames:
                new_s = max(ws, prev_end, first_active * hop_s - 0.08)
                new_e = min(we, (last_active + 1) * hop_s + 0.12)
                if new_e - new_s < min_word_dur_s:
                    new_e = min(we, new_s + min_word_dur_s)
                    if new_e - new_s < min_word_dur_s:
                        new_s = max(ws, prev_end, new_e - min_word_dur_s)
                if new_s > ws + 1e-4 or new_e < we - 1e-4:
                    item["start"] = round(new_s, 3)
                    item["end"] = round(max(new_s + min_word_dur_s, new_e), 3)
                    if audit is not None:
                        audit.append(
                            {
                                "start": round(ws, 3),
                                "end": round(we, 3),
                                "text": str(item.get("word", "")),
                                "action": "clamped",
                                "reason_code": "stretched_clamp",
                            }
                        )
        if float(item["start"]) < prev_end:
            item["start"] = round(prev_end, 3)
        if float(item["end"]) < float(item["start"]) + min_word_dur_s:
            item["end"] = round(float(item["start"]) + min_word_dur_s, 3)
        prev_end = float(item["end"])
        out.append(item)
    return out
