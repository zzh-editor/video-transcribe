#!/usr/bin/env python3
"""
Groq word-level timestamp adapter for Chinese segmentation.

Takes Groq API top-level character-level words, aligns them to segment text,
uses jieba to aggregate into phrase-level timed units, then applies the
existing scoring engine only to abnormal (overlong/overduration) segments.
"""

import math
import os
import struct
import sys
import unicodedata
import warnings
import wave
from pathlib import Path

from refine_segments import (
    _segment_words,
    _fallback_split,
    _MERGE_GAP_S,
)

_PUNCT = frozenset("，、。？！；：,.;:!?…\u201c\u201d\u2018\u2019\u300c\u300d\u300e\u300f"
                   "\u300a\u300b\u3008\u3009\uff08\uff09\uff3b\uff3d"
                   "\u3010\u3011\u300c\u300d" + "\u201c\u201d''\u300e\u300f()[]\u300a\u300b")

# ── Silent-tail/head shrinkage ───────────────────────────────────────
# Groq wraps long silence INTO segments (5s window holding 2-4 chars).
# We shrink a segment's end/start back to its first/last word when silence
# dominates the window. Both edges are trimmed — the original tail-only
# shrink left leading silence bloat (e.g. a 13s segment starting 1.8s before
# speech).

_SILENT_PAD_S = 0.2            # keep a small pad beyond speech
_MIN_SILENT_SHRINK_S = 0.8     # only shrink when we save >= 0.8s
_SILENT_RATIO_THRESHOLD = 0.55  # speech span / segment duration below this = bloated
                               # 0.4 太严：语音只占 40-55% 的段被当作"占比合理"保留整段
                               # 静音，导致上一句字幕尾巴贴着下一句开头（时间轴连一起）

# ── Audio-energy shrinkage for word-less segments ─────────────────────
# Groq words are missing for ~39% of segments (W6单元1). Those segment
# windows swallow leading silence (start == prev end, seamless), which the
# 人工精校版 splits out by listening for pauses. When audio_path is given
# we fall back to an RMS energy profile: pick the speech block that follows
# the longest silence (the main utterance), then move start to it. The
# trailing edge of word-less windows is already accurate in practice, so we
# only touch the start.
_ENERGY_FRAME_S = 0.04         # RMS window/hop in seconds
_ENERGY_MIN_BLOCK_S = 0.12     # a speech run must last this long to count
_ENERGY_MERGE_GAP_S = 0.5      # blocks closer than this are one utterance
_ENERGY_LEAD_PAD_S = 0.25      # keep a small pad before speech onset
_ENERGY_ABS_THRESHOLD = 500.0  # RMS floor below which is noise
_GLOBAL_NOISE_PCT = 5          # whole-file energy percentile treated as noise floor
_GLOBAL_PEAK_PCT = 95          # whole-file energy percentile treated as speech peaks
_GLOBAL_DOWNSAMPLE = 4         # global energy scan hop in units of _ENERGY_FRAME_S
_SMOOTH_K = 3                  # median filter width (frames) before thresholding

# ── Silence-triggered split ────────────────────────────────────────────
# Normal (non-abnormal) segments were previously kept as-is even when they
# internally span 2-16s of silence (19 cases in W6单元2, e.g. #87 2.3s,
# #167 5.9s, #394 6.9s). Those wrap two independent utterances into one
# double-length subtitle. If the largest internal word gap exceeds this
# threshold we force a scoring split even for otherwise-normal segments.
_SILENCE_SPLIT_GAP_S = 0.80   # word gap > this inside a normal segment → split

# ── Overlap repair ─────────────────────────────────────────────────────
# 4 overlapping segments were observed in Enhance output (279-500ms). Groq
# windows overlap; post-processing can leave start < prev_end. A final
# de-overlap trims prev end at cur start.
_OVERLAP_EPS_S = 0.15  # keep 150ms gap after trim so adjacent subtitles
                       # do not feel glued together (20ms read as seamless)

# ── Short-fragment merging ───────────────────────────────────────────
_FRAGMENT_CHAR_LIMIT = 5       # candidate crumb segment: <= 5 visible chars
# Groq wraps speech in ~5s windows; crumbs from the same utterance can sit
# several seconds apart because each window's start is its own silence pad.
# Use a generous gap for crumb runs (word-level when available, window-level
# otherwise) so the sentence can be glued back together.
# With a VAD speech map (chunked mode) reported word gaps are real: the
# manual gold showed W13's "一个拆解 OK" swallowed across a 0.7s pause, and
# humans break at >=0.5s pauses. Only allow true mid-word fragments (gap≈0)
# to glue — 0.45s sits just under the zh pause_threshold (0.3-0.5).
_MERGE_CRUMB_GAP_S = 5.0
_MERGE_CRUMB_GAP_VAD_S = 0.45
# Boundary word span threshold for silence-fill detection. Groq's word
# timestamps extend a word's span to fill silence up to the next word's
# start, so a single CJK character can claim 7-17s. When a boundary
# word's span exceeds this, the word gap is unreliable.
_WORD_FILL_MAX_S = 2.0

# ── Isolated crumb absorption ────────────────────────────────────────
# A lone filler word (OK/然后/对, <=3 chars) can sit in a seconds-long silent
# window: Groq's word timestamps for these span the whole window (unreliable),
# so a 4-11s solo word is produced. When the next segment starts seamlessly
# (gap <= threshold) the word is absorbed into its head, restoring flow.
_ISOLATED_CHAR_LIMIT = 3   # <= 3 visible chars = isolated filler word
_ISOLATED_DUR_S = 3.0      # window longer than this = silence-bloated
_ABSORB_GAP_S = 0.5        # next segment starts within this = seamless

# ── Quality metrics ─────────────────────────────────────────────────
# Groq verbose_json returns per-segment quality signals used by cleanup to
# detect silence-window hallucinations. New segments produced by splitting or
# merging inherit these from their parent so cleanup sees them later.
_QUALITY_KEYS = ("no_speech_prob", "avg_logprob", "compression_ratio")


def _conservative_quality(run: list[dict]) -> dict:
    """Quality metrics for a merged cue: take the *most speech-like* values.

    A real tail glued to a silence-hallucinated neighbour must not inherit
    the neighbour's high no_speech_prob / low avg_logprob, or cleanup deletes
    real text (W13: "这边好像" nsp=0.04 + "嗯" nsp=0.83 merged → deleted).
    """
    out = {}
    nsps = [s["no_speech_prob"] for s in run if "no_speech_prob" in s]
    lps = [s["avg_logprob"] for s in run if "avg_logprob" in s]
    if nsps:
        out["no_speech_prob"] = min(nsps)
    if lps:
        out["avg_logprob"] = max(lps)
    for s in run:
        if "compression_ratio" in s:
            out["compression_ratio"] = s["compression_ratio"]
            break
    return out

# Single-char CJK function words that naturally attach to previous tail
_CN_FUNCTION_WORDS = frozenset("的得地了着过吧吗呢啊呀哦")


def _inherit_quality(parent: dict, children: list[dict]) -> list[dict]:
    """Copy Groq quality metrics from a parent segment onto children produced
    by splitting it. Leaves the originals untouched when not present."""
    inherited = {k: parent[k] for k in _QUALITY_KEYS if k in parent}
    if not inherited:
        return children
    return [{**c, **inherited} for c in children]


def _is_cjk(ch: str) -> bool:
    if not ch:
        return False
    return ('\u4e00' <= ch <= '\u9fff' or '\u3400' <= ch <= '\u4dbf'
            or ch in "。，、！？；：…·—")


def _join_text(a: str, b: str) -> str:
    if not a:
        return b
    if not b:
        return a
    if _is_cjk(a[-1]) and _is_cjk(b[0]):
        return a + b
    return a + " " + b


def _absorb_isolated_crumbs(segments: list[dict]) -> list[dict]:
    """Absorb lone filler words (<=3 chars) sitting in seconds-long silent
    windows into the seamless next segment. Their word timestamps are
    unreliable (they span the whole window), so keeping them as a multi-second
    solo word is wrong; merging restores sentence flow."""
    if len(segments) < 2:
        return segments
    out: list[dict] = []
    i = 0
    n = len(segments)
    while i < n:
        seg = segments[i]
        text = seg.get("text", "").strip()
        n_chars = len(text.replace(" ", "").replace("\u200b", ""))
        dur = (seg.get("end", 0) or 0) - (seg.get("start", 0) or 0)
        is_isolated = n_chars <= _ISOLATED_CHAR_LIMIT and dur > _ISOLATED_DUR_S
        if is_isolated and i + 1 < n:
            nxt = segments[i + 1]
            gap = (nxt.get("start", 0) or 0) - (seg.get("end", 0) or 0)
            if gap <= _ABSORB_GAP_S:
                nxt_text = nxt.get("text", "").strip()
                nxt["text"] = _join_text(text, nxt_text)
                i += 1
                continue
        out.append(seg)
        i += 1
    return out


def _get_script_dir() -> Path:
    return Path(__file__).resolve().parent


def _get_dict_path() -> Path:
    return _get_script_dir().parent / "data" / "jieba_domain_dict.txt"


def _get_tokenizer():
    import jieba
    import sys
    tok = jieba.Tokenizer()
    dict_path = _get_dict_path()
    if dict_path.exists():
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            tok.load_userdict(str(dict_path))
    else:
        print(f"warning: jieba domain dict not found at {dict_path}, using default dictionary",
              file=sys.stderr)
    return tok


def _overlap(word_start: float, word_end: float, seg_start: float, seg_end: float) -> float:
    return max(0.0, min(word_end, seg_end) - max(word_start, seg_start))


def _assign_words_to_segments(words: list[dict], segments: list[dict]) -> list[list[dict]]:
    assigned = [[] for _ in segments]
    for w in words:
        ws, we = w["start"], w["end"]
        best_idx = -1
        best_ov = -1.0
        for i, seg in enumerate(segments):
            ov = _overlap(ws, we, seg["start"], seg["end"])
            if ov > best_ov:
                best_ov = ov
                best_idx = i
        if best_idx < 0 or best_ov <= 0:
            continue
        wp = (ws + we) / 2
        for i, seg in enumerate(segments):
            if i == best_idx:
                continue
            o2 = _overlap(ws, we, seg["start"], seg["end"])
            if abs(o2 - best_ov) < 1e-6:
                if wp >= seg["start"] and wp <= seg["end"]:
                    if abs(wp - (seg["start"] + seg["end"]) / 2) < abs(wp - (segments[best_idx]["start"] + segments[best_idx]["end"]) / 2):
                        best_idx = i
                    elif abs(wp - (seg["start"] + seg["end"]) / 2) == abs(wp - (segments[best_idx]["start"] + segments[best_idx]["end"]) / 2):
                        best_idx = min(i, best_idx)
        assigned[best_idx].append(w)
    return assigned


def _build_char_time_map(seg_text: str, groq_words: list[dict]) -> dict:
    if not groq_words:
        return {}
    groq_concat = ""
    groq_times = []
    for w in groq_words:
        for ch in w["word"]:
            # Units may carry a preserved word gap as a leading space; the
            # text side is compared with spaces removed, so drop them here too.
            if ch.isspace():
                continue
            groq_concat += ch
            groq_times.append((w["start"], w["end"]))
    text_no_ws = seg_text.replace(" ", "").replace("\u200b", "")
    norm_groq = unicodedata.normalize("NFKC", groq_concat)
    # Only strip punctuation that is absent from the Groq words. English tokens
    # like "dot.", "here.", "OK," carry their own punctuation, so ASCII
    # punctuation that appears in norm_groq must stay in content_text to align.
    _norm_char_set = set(norm_groq)
    content_positions = []
    punct_positions = []
    for i, ch in enumerate(text_no_ws):
        if ch in _PUNCT and ch not in _norm_char_set:
            punct_positions.append(i)
        else:
            content_positions.append(i)
    content_text = "".join(text_no_ws[i] for i in content_positions)
    if unicodedata.normalize("NFKC", content_text) != norm_groq:
        return {}
    result = {}
    gi = 0
    text_idx = 0
    for orig_i, ch in enumerate(seg_text):
        if ch.isspace():
            continue
        if ch in _PUNCT:
            # Punctuation the ASR emitted ("Ok,") occupies a Groq index like
            # any other char; punctuation it never emitted does not. Not
            # advancing the index shifted every later char by one, which put
            # English word boundaries mid-word ("tto explo").
            if ch in _norm_char_set:
                if gi < len(groq_times):
                    result[orig_i] = groq_times[gi]
                gi += 1
                continue
            if gi > 0 and gi - 1 < len(groq_times):
                result[orig_i] = groq_times[gi - 1]
            elif gi < len(groq_times):
                result[orig_i] = groq_times[gi]
            elif groq_times:
                result[orig_i] = groq_times[-1]
            continue
        if gi < len(groq_times):
            result[orig_i] = groq_times[gi]
        gi += 1
    for orig_i, ch in enumerate(seg_text):
        if orig_i not in result and not ch.isspace() and groq_times:
            result[orig_i] = groq_times[-1]
    return result


def _check_coverage(seg_text: str, char_times: dict) -> float:
    total = 0
    covered = 0
    for i, ch in enumerate(seg_text):
        if ch.isspace():
            continue
        if ch in _PUNCT:
            continue
        total += 1
        if i in char_times:
            covered += 1
    if total == 0:
        return 1.0
    return covered / total


def _build_phrased_units(seg_text: str, char_times: dict) -> list[dict]:
    tok = _get_tokenizer()
    tokens = list(tok.tokenize(seg_text))
    units = []
    for word, start, end in tokens:
        if not word.strip():
            continue
        char_start_t = char_times.get(start)
        char_end_t = char_times.get(end - 1) if end - 1 >= start else char_times.get(start)
        if char_start_t is None or char_end_t is None:
            return []
        # Line assembly joins units with "" (right for Chinese, which needs no
        # separator), so a dropped word gap would glue English words together
        # ("there" + "are" -> "thereare"). Keep the gap as a leading space.
        if start > 0 and seg_text[start - 1].isspace():
            word = " " + word
        units.append({
            "word": word,
            "start": char_start_t[0],
            "end": char_end_t[1],
        })
    return units


def _is_ascii_ident(word: str) -> bool:
    for ch in word:
        if ch.isascii():
            if not (ch.isalnum() or ch in "+-#_.&/"):
                return False
        else:
            return False
    return True


def _protect_technical_tokens(units: list[dict]) -> list[dict]:
    if not units:
        return units
    merged = [units[0]]
    for u in units[1:]:
        prev = merged[-1]
        prev_text = prev["word"].strip()
        curr_text = u["word"].strip()
        if not prev_text or not curr_text:
            merged.append(u)
            continue
        # A preserved word gap means these are two separate words already —
        # merging them is what cut English in half ("telescope" + " and").
        if u["word"][:1].isspace():
            merged.append(u)
            continue
        is_prev_ascii = _is_ascii_ident(prev_text)
        is_curr_ascii = _is_ascii_ident(curr_text)
        if is_prev_ascii and is_curr_ascii:
            # Keep a space between two alphabetic words (Rookie Awards) but
            # not for symbols (C + + -> C++).
            if prev_text.isalpha() and curr_text.isalpha():
                gap_text = prev["word"] + " " + u["word"]
            else:
                gap_text = prev["word"] + u["word"]
            merged[-1] = {
                "word": gap_text,
                "start": prev["start"],
                "end": u["end"],
            }
        elif is_prev_ascii and not is_curr_ascii:
            merged.append(u)
        elif not is_prev_ascii and is_curr_ascii:
            merged.append(u)
        else:
            merged.append(u)
    return merged


def _is_abnormal(seg: dict, max_chars: int, max_line_ms: int) -> bool:
    text = seg.get("text", "").strip()
    stripped = text.replace(" ", "").replace("\u200b", "")
    char_count = len(stripped)
    duration = (seg.get("end", 0) or 0) - (seg.get("start", 0) or 0)
    duration_ms = duration * 1000
    if char_count > max_chars:
        return True
    if duration_ms > max_line_ms:
        return True
    return False


def _speech_span(seg_words: list[dict]) -> float:
    """Actual speech span (first word start → last word end), ignoring the
    silence padding Groq bakes into the segment window."""
    if len(seg_words) < 2:
        return 0.0
    return seg_words[-1]["end"] - seg_words[0]["start"]


def _max_internal_gap(seg_words: list[dict]) -> float:
    """Largest gap between consecutive words inside a segment."""
    if len(seg_words) < 2:
        return 0.0
    return max(
        seg_words[i]["start"] - seg_words[i - 1]["end"]
        for i in range(1, len(seg_words))
    )


def _has_large_pause(seg_words: list[dict], threshold: float = _SILENCE_SPLIT_GAP_S) -> bool:
    return _max_internal_gap(seg_words) > threshold


def _median_smooth(points: list[tuple[float, float]], k: int = _SMOOTH_K) -> list[tuple[float, float]]:
    """Median filter over the RMS series (k odd). Single-frame energy
    glitches are pulled back, so onset/offset edges do not jitter."""
    if k <= 1 or len(points) < 3:
        return points
    half = k // 2
    vals = [v for _, v in points]
    out = []
    for i in range(len(points)):
        lo = max(0, i - half)
        hi = min(len(points), i + half + 1)
        window = sorted(vals[lo:hi])
        out.append((points[i][0], window[len(window) // 2]))
    return out


def _decode_to_wav(audio_path: str) -> Path:
    """ffmpeg → 16kHz mono s16 WAV。_AudioEnergy 的 RMS 读数只依赖 PCM，
    采样率不必与原音频一致。"""
    import subprocess
    import tempfile

    fd, tmp = tempfile.mkstemp(suffix=".wav", prefix="energy_")
    os.close(fd)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", audio_path,
         "-vn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", "-f", "wav", tmp],
        check=True,
    )
    return Path(tmp)


class _AudioEnergy:
    """Lazy per-window RMS reader over a WAV file, used to recover speech
    boundaries for segments that have no word timestamps."""
    def __init__(self, audio_path: str):
        self._tmp_wav: Path | None = None
        try:
            self._wf = wave.open(audio_path, "rb")
        except (wave.Error, EOFError):
            # 非 WAV 输入（mp3/ogg/m4a…）先转成 16kHz 单声道 s16 WAV 再读
            self._tmp_wav = _decode_to_wav(audio_path)
            self._wf = wave.open(str(self._tmp_wav), "rb")
        self._rate = self._wf.getframerate()
        self._width = self._wf.getsampwidth()
        self._channels = self._wf.getnchannels()
        self._frame_len = self._width * self._channels
        self._total_frames = self._wf.getnframes()
        self._global_rms: list[float] | None = None

    def _read_rms(self, frame_start: int, win_frames: int) -> float | None:
        """RMS over `win_frames` PCM frames starting at `frame_start`."""
        if frame_start >= self._total_frames:
            return None
        self._wf.setpos(frame_start)
        raw = self._wf.readframes(win_frames)
        if not raw:
            return None
        if self._width == 2:
            vals = struct.unpack(f"<{len(raw)//2}h", raw)
        elif self._width == 1:
            vals = tuple(b - 128 for b in raw)
        else:
            return None
        n_chunk = len(vals) // self._channels
        if n_chunk <= 0:
            return None
        s = 0.0
        for ch in range(self._channels):
            ch_vals = vals[ch::self._channels]
            s += sum(v * v for v in ch_vals) / n_chunk
        return math.sqrt(s / self._channels)

    def _global_profile(self) -> list[float]:
        """Coarse whole-file RMS series (cached). The speech threshold is
        derived from fixed percentiles across the whole file; a window-local
        min/max (the old logic) drifts with loudness and background noise,
        which made speech onset jitter from one segment to the next."""
        if self._global_rms is not None:
            return self._global_rms
        step = _ENERGY_FRAME_S * _GLOBAL_DOWNSAMPLE
        hop_frames = max(1, int(step * self._rate))
        win_frames = max(1, int(_ENERGY_FRAME_S * self._rate))
        vals: list[float] = []
        pos = 0
        while pos < self._total_frames:
            rms = self._read_rms(pos, win_frames)
            if rms is None:
                break
            vals.append(rms)
            pos += hop_frames
        self._global_rms = vals
        return vals

    def _threshold(self) -> float:
        """Whole-file stable speech threshold from percentile anchors."""
        vals = self._global_profile()
        if not vals:
            return _ENERGY_ABS_THRESHOLD
        ordered = sorted(vals)

        def _pct(q: int) -> float:
            return ordered[min(len(ordered) - 1, len(ordered) * q // 100)]

        noise = _pct(_GLOBAL_NOISE_PCT)
        peak = _pct(_GLOBAL_PEAK_PCT)
        return max(noise * 3.0, _ENERGY_ABS_THRESHOLD, peak * 0.10)

    def profile(self, t0: float, t1: float) -> list[tuple[float, float]]:
        """(time, RMS) every _ENERGY_FRAME_S within [t0, t1]."""
        step = _ENERGY_FRAME_S
        hop_frames = max(1, int(step * self._rate))
        win_frames = max(1, int(step * self._rate))
        pos_frames = int(t0 * self._rate)
        out = []
        t = t0
        while t < t1 and pos_frames < self._total_frames:
            rms = self._read_rms(pos_frames, win_frames)
            if rms is None:
                break
            out.append((t, rms))
            pos_frames += hop_frames
            t += step
        return out

    def speech_clusters(self, t0: float, t1: float) -> list[tuple[float, float]]:
        """Consecutive above-threshold frames merged into speech clusters."""
        raw = self.profile(t0, t1)
        if not raw:
            return []
        prof = _median_smooth(raw, _SMOOTH_K)
        thr = self._threshold()
        blocks: list[tuple[float, float]] = []
        start_i = None
        for i, (t, v) in enumerate(prof):
            if v >= thr:
                if start_i is None:
                    start_i = i
            elif start_i is not None:
                if (i - start_i) * _ENERGY_FRAME_S >= _ENERGY_MIN_BLOCK_S:
                    blocks.append((prof[start_i][0], prof[i - 1][0] + _ENERGY_FRAME_S))
                start_i = None
        if start_i is not None and (len(prof) - start_i) * _ENERGY_FRAME_S >= _ENERGY_MIN_BLOCK_S:
            blocks.append((prof[start_i][0], prof[-1][0] + _ENERGY_FRAME_S))
        clusters: list[tuple[float, float]] = []
        for b in blocks:
            if clusters and b[0] - clusters[-1][1] < _ENERGY_MERGE_GAP_S:
                clusters[-1] = (clusters[-1][0], max(clusters[-1][1], b[1]))
            else:
                clusters.append(b)
        return clusters

    def close(self):
        try:
            self._wf.close()
        except Exception:
            pass
        if self._tmp_wav is not None:
            try:
                self._tmp_wav.unlink()
            except OSError:
                pass
            self._tmp_wav = None


def _snap_word_spans(words: list[dict], energy, min_dur: float = 0.06,
                     min_saving: float = 0.08) -> list[dict]:
    """Pull each word's span back to the speech inside it.

    Groq stretches a word's end to the next word's start, so consecutive word
    gaps collapse to ~0 and every pause rule downstream (natural breaks,
    _score_gap's pause bonus, crumb gaps) goes blind. Moving both edges to the
    first/last above-threshold frame restores the silence as a real gap.
    Only shrinks, never grows: a span with no speech keeps its original times.
    """
    if not words or energy is None:
        return words
    step = _ENERGY_FRAME_S
    t0 = max(0.0, words[0]["start"] - step)
    prof = _median_smooth(energy.profile(t0, words[-1]["end"] + step), _SMOOTH_K)
    if not prof:
        return words
    thr = energy._threshold()
    on = [v >= thr for _, v in prof]
    out: list[dict] = []
    prev_end = None
    for w in words:
        orig = dict(w)
        i0 = max(0, int(round((w["start"] - t0) / step)))
        i1 = min(len(on), int(round((w["end"] - t0) / step)) + 1)
        idx = [i for i in range(i0, i1) if on[i]]
        if idx and (idx[-1] - idx[0] + 1) * step >= _ENERGY_MIN_BLOCK_S:
            ns = max(w["start"], round(t0 + idx[0] * step, 3))
            ne = min(w["end"], round(t0 + idx[-1] * step + step, 3))
            if ne - ns >= min_dur and (ns - w["start"] >= min_saving
                                       or w["end"] - ne >= min_saving):
                w = dict(w, start=ns, end=ne)
        if prev_end is not None and w["start"] < prev_end:
            w = dict(w, start=prev_end)
            if w["end"] - w["start"] < 0.04:
                w = orig
        out.append(w)
        prev_end = w["end"]
    return out


def _main_speech_cluster(clusters: list[tuple[float, float]], seg_start: float) -> tuple[float, float] | None:
    """Pick the speech cluster that follows the longest silence gap.

    A cluster glued to the window start usually belongs to the previous
    segment's trailing voice (word-less windows are seamless with `prev_end`),
    so the main utterance is the one preceded by the most silence.
    """
    if not clusters:
        return None
    if len(clusters) == 1:
        return clusters[0]
    best = clusters[0]
    best_gap = -1.0
    prev_end = seg_start
    for c in clusters:
        gap = c[0] - prev_end
        if gap > best_gap:
            best = c
            best_gap = gap
        prev_end = max(prev_end, c[1])
    return best


def _shrink_wordless_start(seg: dict, speech_clusters,
                           min_lead: float = _ENERGY_LEAD_PAD_S) -> dict:
    """Move a word-less segment's start to the onset of its main speech
    block and pull the end back to the trailing speech offset, so both the
    swallowed leading and trailing silence reappear.
    The start uses the main speech block (the one following the longest
    silence, avoiding the previous segment's trailing voice); the end uses
    the last speech block so no real speech is cut off.

    ``speech_clusters(t0, t1)`` yields (start, end) speech blocks — either a
    vad_map.SpeechRegions.speech_in (preferred) or the legacy
    _AudioEnergy.speech_clusters fallback.
    """
    seg_start = seg.get("start", 0)
    seg_end = seg.get("end", 0)
    if seg_end - seg_start <= min_lead * 2:
        return seg
    clusters = speech_clusters(seg_start, seg_end)
    main = _main_speech_cluster(clusters, seg_start)
    if main is None:
        return seg
    onset = main[0] - min_lead
    if onset <= seg_start or onset >= seg_end - min_lead:
        return seg
    out = dict(seg)
    out["start"] = onset
    # Tail shrink: trim trailing silence when the last speech block ends
    # well before the window end (>= _MIN_SILENT_SHRINK_S saved avoids jitter).
    last = clusters[-1]
    trailing_saved = seg_end - last[1]
    if trailing_saved >= _MIN_SILENT_SHRINK_S and last[1] + _SILENT_PAD_S < seg_end:
        out["end"] = last[1] + _SILENT_PAD_S
    if out["end"] <= out["start"]:
        return seg
    return out


def _shrink_silent_edges(seg: dict, seg_words: list[dict]) -> dict:
    """Shrink both leading and trailing silence. Returns original when not bloated."""
    if not seg_words:
        return seg
    seg_start = seg.get("start", 0)
    seg_end = seg.get("end", 0)
    seg_dur = seg_end - seg_start
    if seg_dur <= 0:
        return seg
    first_start = seg_words[0]["start"]
    last_end = seg_words[-1]["end"]
    # Clamp word times inside window
    if first_start < seg_start:
        first_start = seg_start
    if last_end > seg_end:
        last_end = seg_end
    span = last_end - first_start if len(seg_words) >= 2 else seg_dur
    # Not bloated → keep as-is (speech fills the window)
    if seg_dur > 0 and span / seg_dur > _SILENT_RATIO_THRESHOLD:
        return seg
    out = dict(seg)
    # Leading shrink
    leading_saved = first_start - seg_start
    if leading_saved >= _MIN_SILENT_SHRINK_S and first_start > seg_start:
        out["start"] = max(seg_start, first_start - _SILENT_PAD_S)
    # Trailing shrink
    trailing_saved = seg_end - last_end
    if trailing_saved >= _MIN_SILENT_SHRINK_S and last_end < seg_end:
        out["end"] = last_end + _SILENT_PAD_S
    # Guard against inversion
    if out["end"] <= out["start"]:
        return seg
    return out


def _anchor_start_to_speech(segments: list[dict], regions) -> list[dict]:
    """Snap a cue's start to its first word (minus pad) when the Groq window
    start sits in silence while the first word sits on speech. W13 gold shows
    human editors put start at speech onset; Groq windows lead by 0.3-2s of
    silence padding. Only trims when VAD confirms both sides."""
    if regions is None:
        return segments
    out: list[dict] = []
    for seg in segments:
        ws = seg.get("words") or []
        start = seg.get("start", 0)
        if (not ws
                or regions.distance_to_speech(start + 0.05) <= 0.15
                or ws[0].get("start") is None):
            out.append(seg)
            continue
        first = float(ws[0]["start"])
        if (first - start >= 0.3
                and regions.distance_to_speech(first + 0.05) <= 0.15):
            snapped = dict(seg)
            snapped["start"] = first - 0.1
            if snapped["start"] > start:  # trim leading silence only
                out.append(snapped)
                continue
        out.append(seg)
    return out


def _deoverlap(segments: list[dict]) -> list[dict]:
    """Ensure segments do not overlap in time. Trims previous end to next start."""
    if len(segments) < 2:
        return segments
    # Sort by start to be safe
    segments = sorted(segments, key=lambda s: s.get("start", 0))
    out = [dict(segments[0])]
    for seg in segments[1:]:
        prev = out[-1]
        cur = dict(seg)
        if cur.get("start", 0) < prev.get("end", 0):
            # Overlap detected; trim prev end
            prev["end"] = max(prev["start"] + 0.1, cur["start"] - _OVERLAP_EPS_S)
        out.append(cur)
    return out


def _shrink_silent_tail(seg: dict, seg_words: list[dict]) -> dict:
    """Shrink a segment's end back to its last word (+ small pad) when the
    segment window is bloated by trailing silence. Returns the original
    segment when there's nothing meaningful to trim (or no words at all)."""
    if not seg_words:
        return seg
    seg_start = seg.get("start", 0)
    seg_end = seg.get("end", 0)
    seg_dur = seg_end - seg_start
    if seg_dur <= 0:
        return seg
    last_end = seg_words[-1]["end"]
    if last_end < seg_start or last_end >= seg_end:
        return seg
    span = _speech_span(seg_words)
    saved = seg_end - last_end
    if saved < _MIN_SILENT_SHRINK_S:
        return seg
    if seg_dur > 0 and span / seg_dur > _SILENT_RATIO_THRESHOLD:
        return seg
    out = dict(seg)
    out["end"] = last_end + _SILENT_PAD_S
    return out


def _vad_split_indices(seg: dict, seg_words: list[dict], regions,
                       gap_threshold: float = _SILENCE_SPLIT_GAP_S) -> list[int]:
    """Split indices from VAD gaps that the word-gap scan misses.

    Groq stretches a boundary word's span across silence up to the next word's
    start, so words[i].start - words[i-1].end collapses to ~0 exactly where
    a seconds-long pause sits. A VAD gap inside the segment marks the real
    boundary; the split index is the first word whose midpoint falls after
    the gap (midpoints are monotonic in practice).
    """
    if regions is None:
        return []
    indices: list[int] = []
    for g0, g1 in regions.internal_gaps(seg.get("start", 0), seg.get("end", 0),
                                         min_len=gap_threshold):
        mid = (g0 + g1) / 2.0
        for i in range(1, len(seg_words)):
            if (seg_words[i]["start"] + seg_words[i]["end"]) / 2.0 > mid:
                # A word straddling the gap midpoint belongs to the LEFT piece
                if (seg_words[i - 1]["start"] + seg_words[i - 1]["end"]) / 2.0 <= mid:
                    indices.append(i)
                break
    return indices


def _split_at_silence(
    seg: dict,
    seg_words: list[dict],
    gap_threshold: float = _SILENCE_SPLIT_GAP_S,
    regions=None,
) -> list[dict] | None:
    """Hard split a segment at word gaps > gap_threshold (plus VAD gaps when
    ``regions`` is given). Returns None if no large gap or if split would
    produce empty pieces. Each piece inherits quality metrics and is clamped
    to its word span + pad."""
    # Find gap indices
    gaps: list[int] = []
    for i in range(1, len(seg_words)):
        gap = seg_words[i]["start"] - seg_words[i - 1]["end"]
        if gap > gap_threshold:
            gaps.append(i)
    # VAD gaps catch the cases word gaps miss (spans stretched over silence)
    gaps.extend(_vad_split_indices(seg, seg_words, regions, gap_threshold))
    gaps = sorted(set(gaps))
    if not gaps:
        return None
    # Need char-time map to slice text accurately
    char_times = _build_char_time_map(seg["text"], seg_words)
    if not char_times:
        return None
    coverage = _check_coverage(seg["text"], char_times)
    if coverage < 0.9:
        return None
    # Build word → char index mapping via tokenizer units
    phrased = _build_phrased_units(seg["text"], char_times)
    if not phrased:
        return None
    phrased = _protect_technical_tokens(phrased)
    # Phrased boundaries correspond to char-time units; but we need to map
    # gap positions in seg_words to phrased indices. Use time overlap:
    # assign each phrased unit to the nearest seg_word by start time.
    # Simpler: reuse seg_words word boundaries directly for split points:
    # map seg_words gap index → character position in seg["text"] via char_times keys
    # char_times keys are orig indices; we can approximate split at word boundary
    # by slicing seg["text"] at the phrased unit that starts at that word time.
    pieces: list[dict] = []
    prev_word_idx = 0
    for gap_idx in gaps + [len(seg_words)]:
        chunk_words = seg_words[prev_word_idx:gap_idx]
        if not chunk_words:
            prev_word_idx = gap_idx
            continue
        # Slice text via phrased units whose time falls inside chunk
        c_start = chunk_words[0]["start"]
        c_end = chunk_words[-1]["end"]
        chunk_phrased = [u for u in phrased if u["start"] >= c_start - 0.05 and u["end"] <= c_end + 0.05]
        if not chunk_phrased:
            # Fallback: use word strings directly, keeping the word gaps —
            # a plain join glued English words ("andthen").
            text_piece = ""
            for w in chunk_words:
                text_piece = _join_text(text_piece, w.get("word", ""))
        else:
            text_piece = "".join(u.get("word", "") for u in chunk_phrased)
        text_piece = text_piece.strip()
        if not text_piece:
            prev_word_idx = gap_idx
            continue
        piece = {
            "start": chunk_words[0]["start"] - _SILENT_PAD_S * 0.5,
            "end": chunk_words[-1]["end"] + _SILENT_PAD_S,
            "text": text_piece,
            "words": list(chunk_words),
        }
        # Clamp inside original window
        piece["start"] = max(seg.get("start", 0), piece["start"])
        piece["end"] = min(seg.get("end", 0), piece["end"])
        if piece["end"] > piece["start"]:
            if pieces and pieces[-1]["end"] > piece["start"]:
                # Stretched word spans overshoot into the next piece (VAD
                # splits have no word gap to separate them)
                pieces[-1]["end"] = max(pieces[-1]["start"] + 0.1,
                                         piece["start"] - _OVERLAP_EPS_S)
            pieces.append(piece)
        prev_word_idx = gap_idx
    if len(pieces) < 2:
        return None
    # Verify text integrity
    combined = "".join(p.get("text", "") for p in pieces)
    if combined.replace(" ", "").replace("\u200b", "") != seg["text"].replace(" ", "").replace("\u200b", ""):
        return None
    return pieces


def _split_seg_with_words(
    seg: dict,
    seg_words: list[dict],
    max_chars: int,
    max_line_ms: int,
    pause_threshold: float,
    regions=None,
) -> list[dict]:
    """Try a scoring-based split using word timestamps; fall back to the
    ratio/punctuation splitter on any failure. Returns >=1 segments."""
    # Hard silence split takes priority: a 0.8s+ gap inside a segment must
    # produce separate subtitles even when the pre-gap chunk is short (e.g.
    # "OK" before 2s silence). Scoring engine enforces MIN_LINE_CHARS and
    # would otherwise keep them together.
    hard = _split_at_silence(seg, seg_words, _SILENCE_SPLIT_GAP_S, regions=regions)
    if hard is not None and len(hard) >= 2:
        # Recursively refine each hard piece with scoring for residual overlong
        refined: list[dict] = []
        for piece in hard:
            # Piece may still be overlong; run scoring split
            sub_words = piece.get("words", [])
            char_times = _build_char_time_map(piece["text"], sub_words)
            if char_times and _check_coverage(piece["text"], char_times) >= 0.9:
                phrased = _build_phrased_units(piece["text"], char_times)
                if phrased:
                    phrased = _protect_technical_tokens(phrased)
                    if len(phrased) >= 2:
                        max_dur = max_line_ms / 1000.0
                        lines = _segment_words(phrased, max_chars=max_chars, max_dur=max_dur, pause_threshold=pause_threshold)
                        if lines and "".join(l.get("text","") for l in lines).replace(" ", "").replace("\u200b","") == piece["text"].replace(" ", "").replace("\u200b",""):
                            # verify before accepting scored lines
                            if _verify_text(lines, piece["text"]) and _verify_times(lines, piece.get("start", 0), piece.get("end", 0)):
                                refined.extend(lines)
                            else:
                                print(f"warning: hard-split piece verify failed at {piece.get('start'):.2f}s",
                                      file=sys.stderr)
                                refined.append(piece)
                            continue
            refined.append(piece)
        if not _verify_segments_integrity(refined, "hard-split"):
            print("warning: hard-split integrity failed, fallback to original segment", file=sys.stderr)
            return _fallback_split(seg, max_chars, max_line_ms)
        return refined

    char_times = _build_char_time_map(seg["text"], seg_words)
    if not char_times:
        return _fallback_split(seg, max_chars, max_line_ms)
    coverage = _check_coverage(seg["text"], char_times)
    if coverage < 0.9:
        return _fallback_split(seg, max_chars, max_line_ms)
    phrased = _build_phrased_units(seg["text"], char_times)
    if not phrased:
        return _fallback_split(seg, max_chars, max_line_ms)
    phrased = _protect_technical_tokens(phrased)
    if len(phrased) < 2:
        return [seg]
    max_dur = max_line_ms / 1000.0
    lines = _segment_words(
        phrased,
        max_chars=max_chars,
        max_dur=max_dur,
        pause_threshold=pause_threshold,
    )
    if not lines:
        return [seg]
    combined_text = "".join(l.get("text", "") for l in lines)
    if (combined_text.replace(" ", "").replace("\u200b", "")
            != seg["text"].replace(" ", "").replace("\u200b", "")):
        return [seg]
    # Groq word spans bleed past the segment window (a 0-16s window whose
    # words end at 16.06s). Clamp rather than reject: a rejected split falls
    # back to ratio cuts that land mid-word ("tto explo").
    for l in lines:
        l["start"] = max(l["start"], seg.get("start", l["start"]))
        l["end"] = min(l["end"], seg.get("end", l["end"]))
    # Verify mutation integrity — fallback on failure
    if not _verify_text(lines, seg["text"]):
        print(f"warning: split text mismatch for segment {seg.get('start'):.2f}s, fallback",
              file=sys.stderr)
        return _fallback_split(seg, max_chars, max_line_ms)
    if not _verify_times(lines, seg.get("start", 0), seg.get("end", 0)):
        print(f"warning: split time invalid for segment {seg.get('start'):.2f}s, fallback",
              file=sys.stderr)
        return _fallback_split(seg, max_chars, max_line_ms)
    return lines


def _is_ascii_word(text: str) -> bool:
    t = text.strip()
    return bool(t) and all(c.isascii() and (c.isalnum() or c in "+-#_.&/") or c == " " for c in t) and any(c.isalpha() for c in t)


import re as _re_merge

_TRAILING_ASCII_RE = _re_merge.compile(r"[A-Za-z0-9][A-Za-z0-9+\-#_.&/]*$")
_LEADING_ASCII_RE = _re_merge.compile(r"^[A-Za-z0-9][A-Za-z0-9+\-#_.&/]*")


def _trailing_ascii(text: str) -> str | None:
    m = _TRAILING_ASCII_RE.search(text.strip())
    return m.group(0) if m else None


def _leading_ascii(text: str) -> str | None:
    m = _LEADING_ASCII_RE.search(text.strip())
    return m.group(0) if m else None


def _is_delimited(text: str, token: str, at_end: bool) -> bool:
    """True when token sits next to whitespace, ASCII punctuation or a text
    edge — i.e. a whole word rather than a slice of a longer word. CJK
    neighbours mean the token is glued into a CJK run (``加个de``)."""
    pos = text.rfind(token) if at_end else text.find(token)
    if pos < 0:
        return False
    if at_end:
        return pos == 0 or _is_word_edge(text[pos - 1])
    return pos + len(token) == len(text) or _is_word_edge(text[pos + len(token)])


def _is_word_edge(ch: str) -> bool:
    return ch.isspace() or (ch.isascii() and not ch.isalnum())


def _join_boundary(prev_text: str, nxt_text: str, trailing: str, leading: str) -> str:
    """Join two segments split inside/around an English phrase.

    Insert a space when the boundary tokens are whole words (Rookie + Awards,
    start to + explore how) or a capitalised word follows lowercase; fragments
    sliced out of one word (de + saturation, off + er) rejoin without a space.
    """
    if leading[0].isupper() and trailing[-1].islower():
        return prev_text + " " + nxt_text
    if (_is_delimited(prev_text.strip(), trailing, at_end=True)
            and _is_delimited(nxt_text.strip(), leading, at_end=False)):
        return prev_text + " " + nxt_text
    if len(trailing) > 3 and len(leading) > 3:
        return prev_text + " " + nxt_text
    return prev_text + nxt_text


def _merge_english_phrase_segments(segments: list[dict]) -> list[dict]:
    """Merge adjacent English phrase segments split across Groq windows (e.g. Rookie / Awards).

    Groq often wraps a Chinese sentence with an embedded English phrase and the
    English words land on different windows: ``国际性的这个Rookie`` + ``Awards这个比赛``.
    The suffix/prefix extraction handles hybrid segments — the whole token check
    would miss because the text contains CJK.
    """
    if len(segments) < 2:
        return segments
    out: list[dict] = []
    i = 0
    n = len(segments)
    while i < n:
        seg = segments[i]
        if i + 1 < n:
            nxt = segments[i + 1]
            prev_text = seg.get("text", "").strip()
            nxt_text = nxt.get("text", "").strip()
            gap = nxt.get("start", 0) - seg.get("end", 0)
            trailing = _trailing_ascii(prev_text)
            leading = _leading_ascii(nxt_text)
            if gap <= 0.6 and trailing and leading:
                # Don't merge across sentence boundaries: trailing terminal
                # punctuation (.?!) signals the first segment is self-contained.
                if trailing[-1] in ".!?":
                    pass  # fall through to out.append(seg) below
                # Check if merging keeps reasonable length and phrase is continuous speech
                elif len((prev_text + " " + nxt_text).replace(" ", "")) <= 60:
                    merged_text = _join_boundary(prev_text, nxt_text, trailing, leading)
                    merged = {
                        "start": seg["start"],
                        "end": nxt["end"],
                        "text": merged_text,
                    }
                    for k in _QUALITY_KEYS:
                        if k in seg:
                            merged[k] = seg[k]
                        elif k in nxt:
                            merged[k] = nxt[k]
                    # merge word lists if present
                    w = []
                    if seg.get("words"):
                        w.extend(seg["words"])
                    if nxt.get("words"):
                        w.extend(nxt["words"])
                    if w:
                        merged["words"] = w
                    out.append(merged)
                    i += 2
                    continue
        out.append(seg)
        i += 1
    return out


def _attach_cn_particle(segments: list[dict]) -> list[dict]:
    """Attach a lone CJK function-word fragment (``的``/``了`` etc.) that sits
    between two longer utterances back onto the previous segment. Groq can
    split ``在一线在职的`` into ``在一线在职`` + ``的`` + next sentence, leaving
    a 1-char orphan that ``_merge_fragments_groq`` does not catch because its
    neighbours are long."""
    if len(segments) < 2:
        return segments
    out: list[dict] = []
    i = 0
    n = len(segments)
    while i < n:
        if out and i < n:
            prev = out[-1]
            cur = segments[i]
            cur_text = cur.get("text", "").strip()
            # single-char CJK function word orphan
            if len(cur_text) == 1 and cur_text in _CN_FUNCTION_WORDS:
                prev_text = prev.get("text", "").strip()
                gap = cur.get("start", 0) - prev.get("end", 0)
                if prev_text and prev_text[-1] not in _PUNCT and gap < _MERGE_GAP_S + 0.2:
                    # avoid ``的的`` stacking
                    if not (prev_text[-1] == cur_text):
                        combined = prev_text + cur_text
                        if len(combined.replace(" ", "")) <= 60:
                            out[-1] = {
                                "start": prev["start"],
                                "end": cur["end"],
                                "text": combined,
                            }
                            # carry words if present
                            w = []
                            if prev.get("words"):
                                w.extend(prev["words"])
                            if cur.get("words"):
                                w.extend(cur["words"])
                            if w:
                                out[-1]["words"] = w
                            for k in _QUALITY_KEYS:
                                if k in prev:
                                    out[-1][k] = prev[k]
                            i += 1
                            continue
        out.append(segments[i])
        i += 1
    return out


def _merge_fragments_groq(segments: list[dict], energy=None, regions=None) -> list[dict]:
    """Merge runs of adjacent tiny segments (Groq splits a sentence into
    2-4 char crumbs spread across ~5s silence-bloated windows)."""
    if len(segments) < 2:
        return segments

    def _crumb_gap(prev_seg: dict, nxt_seg: dict) -> float:
        """Distance between two candidate crumbs. VAD speech regions are the
        ground truth when available (Groq word spans stretch across silence
        and window boundaries are seamless even across real pauses); then
        word timestamps; then the RMS energy fallback; else window gap."""
        if regions is not None:
            p_sp = regions.speech_in(prev_seg["start"], prev_seg["end"])
            n_sp = regions.speech_in(nxt_seg["start"], nxt_seg["end"])
            if p_sp and n_sp:
                return max(0.0, n_sp[0][0] - p_sp[-1][1])
        prev_words = prev_seg.get("words", [])
        nxt_words = nxt_seg.get("words", [])
        if prev_words and nxt_words:
            g = nxt_words[0]["start"] - prev_words[-1]["end"]
            # Groq's word timestamps push word spans across silence. If a
            # boundary word's span is far too long, the gap calculation is
            # poisoned — fall back to energy-anchored speech gap.
            if energy is not None and (
                prev_words[-1]["end"] - prev_words[-1]["start"] > _WORD_FILL_MAX_S
                or nxt_words[0]["end"] - nxt_words[0]["start"] > _WORD_FILL_MAX_S
            ):
                pc = energy.speech_clusters(prev_seg["start"], prev_seg["end"])
                nc = energy.speech_clusters(nxt_seg["start"], nxt_seg["end"])
                if pc and nc:
                    g = max(g, nc[0][0] - pc[-1][1])
            return g
        if prev_words or nxt_words:
            # One side lost its words (e.g. fallback-split crumbs). Window
            # boundaries are seamless for Groq (next.start == prev.end), so
            # the raw boundary gap is meaningless — trust energy if we have it.
            if energy is not None:
                pc = energy.speech_clusters(prev_seg["start"], prev_seg["end"])
                nc = energy.speech_clusters(nxt_seg["start"], nxt_seg["end"])
                if pc and nc:
                    return nc[0][0] - pc[-1][1]
        return nxt_seg["start"] - prev_seg["end"]

    out: list[dict] = []
    i = 0
    n = len(segments)
    while i < n:
        seg = segments[i]
        text = seg.get("text", "").strip()
        if len(text.replace(" ", "").replace("\u200b", "")) > _FRAGMENT_CHAR_LIMIT:
            out.append(seg)
            i += 1
            continue
        buf_text = text
        buf_start = seg["start"]
        buf_end = seg["end"]
        buf_words = list(seg.get("words", []))
        run = [seg]
        last = seg
        # With a VAD map the gaps are real: only near-zero gaps (mid-word
        # fragments) may glue; a >=0.5s pause is a sentence boundary to keep.
        gap_limit = _MERGE_CRUMB_GAP_VAD_S if regions is not None else _MERGE_CRUMB_GAP_S
        j = i + 1
        while j < n:
            nxt = segments[j]
            nxt_text = nxt.get("text", "").strip()
            if len(nxt_text.replace(" ", "").replace("\u200b", "")) > _FRAGMENT_CHAR_LIMIT:
                break
            if _crumb_gap(last, nxt) > gap_limit:
                break
            # Crumbs cut at a word boundary need their gap back; crumbs with
            # no word timestamps are mid-word slices and must stay glued.
            buf_text = (_join_text(buf_text, nxt_text) if nxt.get("words")
                        else buf_text + nxt_text)
            buf_end = nxt["end"]
            buf_words.extend(nxt.get("words", []))
            run.append(nxt)
            last = nxt
            j += 1
        if j - i >= 2:
            merged = {
                "start": buf_start,
                "end": buf_end,
                "text": buf_text,
            }
            merged.update(_conservative_quality(run))
            if buf_words:
                merged["words"] = buf_words
                merged = _shrink_silent_tail(merged, buf_words)
            out.append(merged)
            i = j
            continue
        out.append(seg)
        i += 1
    return out


def _verify_text(units: list[dict], orig_text: str) -> bool:
    reconstructed = "".join(u.get("word", u.get("text", "")) for u in units)
    reco_stripped = reconstructed.replace(" ", "").replace("\u200b", "")
    orig_stripped = orig_text.replace(" ", "").replace("\u200b", "")
    return reco_stripped == orig_stripped


def _verify_times(units: list[dict], seg_start: float, seg_end: float) -> bool:
    for u in units:
        if u["start"] >= u["end"]:
            return False
        if u["start"] < seg_start - 0.05 or u["end"] > seg_end + 0.05:
            return False
    for i in range(1, len(units)):
        if units[i]["start"] < units[i - 1]["end"] - 0.01:
            return False
    return True


def _verify_segments_integrity(segments: list[dict], context: str) -> bool:
    """Runtime invariant: segments must be monotonic, non-overlapping, non-empty text."""
    for idx, seg in enumerate(segments):
        if seg.get("end", 0) <= seg.get("start", 0):
            print(f"warning: groq_word_adapter [{context}] segment {idx} bad time "
                  f"{seg.get('start')} -> {seg.get('end')}", file=sys.stderr)
            return False
        if not seg.get("text", "").strip():
            print(f"warning: groq_word_adapter [{context}] segment {idx} empty text",
                  file=sys.stderr)
            return False
        if idx > 0 and seg.get("start", 0) < segments[idx - 1].get("end", 0) - 0.01:
            print(f"warning: groq_word_adapter [{context}] overlap at {idx} "
                  f"{segments[idx-1].get('end')} -> {seg.get('start')}", file=sys.stderr)
            return False
    return True


def _should_force_split(seg: dict, seg_words: list[dict], regions=None) -> bool:
    """Normal segment that internally spans a large silence gap should still be split."""
    if len(seg_words) < 2:
        return False
    # Only care if gap is large enough to be a paragraph pause
    if _has_large_pause(seg_words, _SILENCE_SPLIT_GAP_S):
        return True
    # VAD sees pauses the stretched word spans hide (gap collapsed to ~0)
    return bool(_vad_split_indices(seg, seg_words, regions, _SILENCE_SPLIT_GAP_S))


def refine_groq_segments(
    segments: list[dict],
    top_words: list[dict],
    max_chars: int = 15,
    max_line_ms: int = 3000,
    pause_threshold: float = 0.3,
    full_segment: bool = False,
    audio_path: str | None = None,
    regions=None,
) -> list[dict]:
    """Refine Groq segments.

    - Abnormal (overlong/overduration) segments are always re-segmented
      using the scoring engine (or the fallback splitter).
    - Normal segments keep their original boundary, but when the window is
      bloated by silence they are shrunk on both edges to the speech span.
    - Normal segments that internally contain a large word gap (>0.8s) are
      force-split via the scoring engine — these are the 19 silence-spanning
      cases (2-16s gaps) that previously became double-length subtitles.
      With ``regions`` (vad_map.SpeechRegions) VAD gaps also trigger splits
      the stretched word spans hide, and crumb merge gaps use real speech.
    - Segments WITHOUT word timestamps keep their window untouched except,
      when a speech map is available (VAD preferred, RMS energy fallback),
      their start is pulled back to the main speech cluster so swallowed
      inter-segment silence reappears.
    - When ``full_segment`` is True every segment WITH usable word timestamps
      is passed through the scoring engine (not just abnormal ones).
    - When ``audio_path`` is given, each word's span is first trimmed to the
      speech it covers (``_snap_word_spans``), so the pauses Groq's
      silence-filled spans hide become real gaps again.
    - Finally, runs of adjacent tiny crumbs are merged back together and
      overlaps are repaired.
    """
    energy = _AudioEnergy(audio_path) if audio_path else None

    def _speech_clusters(t0: float, t1: float) -> list[tuple[float, float]]:
        if regions is not None:
            return regions.speech_in(t0, t1)
        if energy is not None:
            return energy.speech_clusters(t0, t1)
        return []
    # Pre-merge English phrase split across Groq windows (e.g. Rookie / Awards)
    # before per-segment abnormal handling, so the phrase is kept together and
    # the combined window is split with proper Chinese breaks.
    # Only when we have word timestamps can we safely re-split the merged
    # window with the scoring engine; for the no-word SRT fallback keep
    # original boundaries to avoid creating an overlong merged line.
    if len(segments) > 1 and top_words:
        pre = _merge_english_phrase_segments(segments)
        if len(pre) != len(segments):
            segments = pre
    assigned = _assign_words_to_segments(top_words, segments)
    # Groq fills each word's span up to the next word's start, which zeroes
    # every inter-word gap. Restore them from the audio before any pause-based
    # rule (natural breaks, force-split, crumb gaps) reads a gap.
    if energy is not None:
        assigned = [_snap_word_spans(ws, energy) for ws in assigned]
    out = []
    for seg_idx, seg in enumerate(segments):
        seg_words = assigned[seg_idx]
        has_content_words = bool(seg_words)
        if not has_content_words:
            if energy is not None or regions is not None:
                out.append(_shrink_wordless_start(seg, _speech_clusters))
            else:
                out.append(seg)
            continue
        if not _is_abnormal(seg, max_chars, max_line_ms):
            if full_segment:
                out.extend(_inherit_quality(seg, _split_seg_with_words(
                    seg, seg_words, max_chars, max_line_ms, pause_threshold, regions=regions)))
            elif _should_force_split(seg, seg_words, regions):
                # Large internal silence → must split even though char/dur are normal
                out.extend(_inherit_quality(seg, _split_seg_with_words(
                    seg, seg_words, max_chars, max_line_ms, pause_threshold, regions=regions)))
            else:
                shrunk_seg = _shrink_silent_edges(seg, seg_words)
                # Preserve word timestamps for final post-shrink/deoverlap
                if seg_words:
                    shrunk_seg["words"] = list(seg_words)
                out.append(shrunk_seg)
            continue
        pieces = _split_seg_with_words(seg, seg_words, max_chars, max_line_ms,
                                       pause_threshold, regions=regions)
        # Verify split integrity before extending; fallback to original on failure
        if not _verify_segments_integrity(pieces, f"split-seg-{seg_idx}"):
            print(f"warning: split verification failed for seg {seg_idx}, keeping original",
                  file=sys.stderr)
            pieces = [seg]
            if seg_words:
                pieces[0] = dict(pieces[0])
                pieces[0]["words"] = list(seg_words)
        # If split returned original segment (no words), attach words for final shrink
        if len(pieces) == 1 and not pieces[0].get("words"):
            pieces[0]["words"] = list(seg_words)
            pieces[0] = _shrink_silent_edges(pieces[0], seg_words)
        out.extend(_inherit_quality(seg, pieces))
    # Mutation exit 1: after merge fragments
    _merge_before = len(out)
    out = _merge_fragments_groq(out, energy=energy, regions=regions)
    # Only merge English phrases when we have word timestamps to re-split
    # otherwise a no-word SRT merge (e.g. 10+21=31 chars) becomes super-long with no fallback
    if top_words:
        out = _merge_english_phrase_segments(out)
    out = _attach_cn_particle(out)
    # Re-split any still-abnormal segments created by merging (e.g. Rookie + Awards -> 31ch)
    # Allow a small tolerance (+3 chars) for phrase integrity (Rookie Awards = 18)
    # to avoid re-splitting a phrase-preserving segment and breaking the word.
    resplit: list[dict] = []
    for seg in out:
        if _is_abnormal(seg, max_chars + 3, max_line_ms):
            ws = seg.get("words", [])
            if ws:
                pieces = _split_seg_with_words(seg, ws, max_chars, max_line_ms,
                                               pause_threshold, regions=regions)
                if pieces and len(pieces) > 1:
                    resplit.extend(_inherit_quality(seg, pieces))
                else:
                    fb = _fallback_split(seg, max_chars, max_line_ms)
                    resplit.extend(_inherit_quality(seg, fb if fb else [seg]))
            else:
                fb = _fallback_split(seg, max_chars, max_line_ms)
                if energy is not None:
                    fb = [_shrink_wordless_start(p, _speech_clusters) for p in fb]
                resplit.extend(_inherit_quality(seg, fb if fb else [seg]))
        else:
            resplit.append(seg)
    out = resplit
    if not _verify_segments_integrity(out, "merge-fragments"):
        print("warning: merge-fragments integrity check failed", file=sys.stderr)
    # Mutation exit 2: after absorb + deoverlap
    out = _absorb_isolated_crumbs(out)
    out = _deoverlap(out)
    if not _verify_segments_integrity(out, "deoverlap-1"):
        print("warning: deoverlap-1 integrity check failed", file=sys.stderr)
    # Snap starts sitting in silence padding back to speech onset (gold W13)
    out = _anchor_start_to_speech(out, regions)
    # Final edge shrink after merging/absorbing (merged windows can become bloated)
    # Re-assign words for the merged segments is lossy, so only shrink when we have words
    shrunk = []
    for seg in out:
        ws = seg.get("words", [])
        if ws:
            shrunk.append(_shrink_silent_edges(seg, ws))
        else:
            shrunk.append(seg)
    # De-overlap again after shrink — final mutation exit
    final = _deoverlap(shrunk)
    if energy is not None:
        energy.close()
    if not _verify_segments_integrity(final, "final"):
        print("warning: final deoverlap integrity check failed", file=sys.stderr)
    return final
