"""EDL reverse mapping, hallucination filtering, T2S conversion, word alignment,
strict single-line balanced greedy segmentation, and atomic SRT/words.json writers.

Uses only Python 3.10+ stdlib.
"""

from __future__ import annotations

import bisect
from difflib import SequenceMatcher
import json
import math
import os
from pathlib import Path
import re
import unicodedata

from audio_pipeline import EDLEntry, EDLManifest, SAMPLE_RATE, fs_path

# Reused legacy constants from refine_segments.py and cleanup_segments.py.
STRONG_PUNCT = frozenset("。！？.?!…")
WEAK_PUNCT = frozenset("，、；：,:;")

BAD_LINE_START = frozenset({
    "在", "对", "给", "为", "把", "被", "从", "向",
    "和", "与", "跟", "同", "及",
    "关于", "对于", "根据", "经过", "通过", "除了",
    "因为", "但是", "所以", "不过", "然而", "而且", "并且",
    "如果", "虽然", "尽管", "由于", "为了", "除非",
    "当", "随着", "作为",
    "那", "那么",
    "for", "to", "with", "about", "because", "but", "so",
    "and", "then", "however", "although",
})

BAD_LINE_END = frozenset({
    "因为", "但是", "所以", "然后", "不过",
    "然而", "而且", "并且",
    "如果", "虽然", "尽管", "由于",
    "because", "but", "so", "and", "then", "however",
})

GOOD_LINE_START = frozenset({
    "首先", "其次", "然后", "接着",
    "另外", "还有", "此外", "同样",
    "比如说", "举个例子", "说白了",
    "也就是说", "所以说",
    "我们来", "我们再来", "来看一下",
    "到时候", "有时候", "接下来",
})

SEMANTIC_START = frozenset({
    "你", "我", "我们", "你们", "它", "他们", "她们",
    "这个", "那个", "这种", "那种", "这样", "那样",
    "因为", "所以", "但是", "不过", "那", "那么", "然后",
    "其实", "最终", "最后", "首先", "就是", "可能", "应该",
    "如果说", "那我们", "所以说",
})

_SEMANTIC_START_BLOCKED_PREFIX = frozenset("的得地着了过")

KNOWN_HALLUCINATIONS = frozenset({
    "请不吝点赞订阅转发打赏支持",
    "明镜与点点栏目",
    "请准确转写专业",
    "保持简体中文",
})

MIN_HALLUCINATION_LEN = 30
MIN_UNIQUE_CHARS_RATIO = 0.04
HALLUC_DURATION_S = 1.0
HALLUC_MIN_CHARS = 15
HALLUC_MIN_CHARS_PER_SEC = 15.0
HALLUC_MIN_CHARS_PER_SEC_EN = 25.0
SPARSE_DURATION_S = 20.0
SPARSE_MAX_CHARS_PER_SEC = 0.5
NO_SPEECH_PROB_THRESHOLD = 0.8
AVG_LOGPROB_THRESHOLD = -1.0
MIN_HALLUC_TEXT_CHARS = 4
OFFSPEECH_MAX_OVERLAP_S = 0.3
OFFSPEECH_MIN_DISTANCE_S = 2.0

_OVERLAP_EPS_S = 0.15
DEFAULT_MAX_LINE_VW = 50
SPLIT_WINDOW_VW = 8
SHORT_MERGE_VW = 10
SHORT_MERGE_DUR_S = 0.8
SHORT_MERGE_GAP_S = 0.15
MAX_CUE_DUR_S = 6.0
HARD_PAUSE_S = 0.45
MICRO_PAUSE_S = 0.20
MIN_WORD_DUR_S = 0.010
MIN_CUE_DUR_S = 0.120

_OPEN_BRACKETS = "(\uff08[\u3010\u300a\u201c\u2018"
_CLOSE_BRACKETS = ")\uff09]\u3011\u300b\u201d\u2019"
_ATOMIC_RE = re.compile(r"[A-Za-z0-9]+(?:[+\-_./&%#:][A-Za-z0-9]+)*")


def _strip_ws(text: str) -> str:
    return "".join(text.split()).replace("\u200b", "")


def _normalize_text(text: str) -> str:
    return _strip_ws(text).lower()


def _clean_single_line(text: str) -> str:
    return re.sub(r"[\r\n]+", " ", text).strip()


def visual_width(text: str) -> int:
    """Compute visual width: east_asian_width 'F'/'W' -> 2, all others -> 1."""
    total = 0
    for ch in text:
        ea = unicodedata.east_asian_width(ch)
        total += 2 if ea in ("F", "W") else 1
    return total


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"


def _is_latin_text(text: str) -> bool:
    for ch in text:
        if _is_cjk(ch):
            return False
    return bool(text.strip())


def _is_english_lang(language: str | None) -> bool:
    if not language:
        return False
    return language.lower() in ("en", "english")


def _is_punct_only(text: str) -> bool:
    t = text.strip()
    return bool(t) and not any(ch.isalnum() or _is_cjk(ch) for ch in t)


def _record_audit(
    audit: list[dict] | None,
    start: float,
    end: float,
    text: str,
    action: str,
    reason_code: str,
) -> None:
    if audit is not None:
        audit.append(
            {
                "start": round(float(start), 3),
                "end": round(float(end), 3),
                "text": text,
                "action": action,
                "reason_code": reason_code,
            }
        )


def _map_packed_point_in_entry(packed_t: float, entry: EDLEntry) -> float:
    clamped = max(entry.packed_start, min(entry.packed_end, packed_t))
    return entry.orig_start + (clamped - entry.packed_start)


def _overlapping_entries(entries: list[EDLEntry], starts: list[float], p_start: float, p_end: float) -> list[EDLEntry]:
    """Binary-search EDL entries whose voiced range overlaps [p_start, p_end]."""
    if not entries:
        return []
    idx = max(0, bisect.bisect_right(starts, p_start) - 1)
    hits: list[EDLEntry] = []
    while idx < len(entries):
        entry = entries[idx]
        if entry.packed_start > p_end:
            break
        if entry.packed_end > p_start and entry.packed_start < p_end:
            hits.append(entry)
        elif p_start == p_end and entry.packed_start <= p_start <= entry.packed_end:
            hits.append(entry)
        idx += 1
    return hits


def _chunk_get(chunk_resp: object, key: str, default):
    if isinstance(chunk_resp, dict):
        return chunk_resp.get(key, default)
    return getattr(chunk_resp, key, default)


def map_chunk_to_original(
    chunk_resp: object,
    chunk_spec: object,
    edl: EDLManifest,
    base_start_time: float,
    audit: list[dict] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Map chunk-relative segments and words back to original timeline via binary-search EDL."""
    raw_segs = _chunk_get(chunk_resp, "segments", []) or []
    raw_words = _chunk_get(chunk_resp, "words", []) or []

    offset_s = (
        chunk_spec.packed_start
        if hasattr(chunk_spec, "packed_start")
        else float(chunk_spec["packed_start"])
    )
    ov_fallback = bool(
        chunk_spec.overlap_fallback
        if hasattr(chunk_spec, "overlap_fallback")
        else chunk_spec.get("overlap_fallback", False)
    )
    trim_s = float(
        chunk_spec.trim_start_packed
        if hasattr(chunk_spec, "trim_start_packed")
        else chunk_spec.get("trim_start_packed", offset_s)
    )
    trim_e = float(
        chunk_spec.trim_end_packed
        if hasattr(chunk_spec, "trim_end_packed")
        else chunk_spec.get("trim_end_packed", float("inf"))
    )
    base_add = float(base_start_time) if (base_start_time is not None and float(base_start_time) > 0.0) else 0.0

    entries = edl.entries
    entry_starts = [e.packed_start for e in entries]

    mapped_words: list[dict] = []
    # Keep paired (packed_start, packed_end, mapped_word_dict) for splitting cross-pad segments.
    word_pairs: list[tuple[float, float, dict]] = []

    for w in raw_words:
        wt = str(w.get("word", ""))
        if not _strip_ws(wt):
            continue
        ps = offset_s + float(w.get("start", 0.0))
        pe = offset_s + float(w.get("end", ps - offset_s))
        if pe < ps:
            pe = ps

        if ov_fallback:
            mid = (ps + pe) / 2.0
            if mid < trim_s or mid >= trim_e:
                _record_audit(audit, ps, pe, wt, "removed", "overlap_trim")
                continue

        hits = _overlapping_entries(entries, entry_starts, ps, pe)
        if not hits:
            _record_audit(audit, ps, pe, wt, "removed", "pad_interior")
            continue

        # Choose entry with largest overlap with this word.
        best = max(hits, key=lambda e: min(pe, e.packed_end) - max(ps, e.packed_start))
        clamped_ps = max(best.packed_start, ps)
        clamped_pe = min(best.packed_end, pe)
        if clamped_ps > ps + 1e-4 or clamped_pe < pe - 1e-4:
            _record_audit(audit, ps, pe, wt, "clamped", "stretched_clamp")
        os_ = base_add + _map_packed_point_in_entry(clamped_ps, best)
        oe_ = base_add + _map_packed_point_in_entry(clamped_pe, best)
        if oe_ < os_:
            oe_ = os_
        mw = {"word": wt, "start": round(os_, 3), "end": round(oe_, 3)}
        mapped_words.append(mw)
        word_pairs.append((clamped_ps, clamped_pe, mw))

    mapped_segs: list[dict] = []
    for seg in raw_segs:
        text = _clean_single_line(str(seg.get("text", "")))
        if not text:
            continue
        ps = offset_s + float(seg.get("start", 0.0))
        pe = offset_s + float(seg.get("end", ps - offset_s))
        if pe < ps:
            pe = ps

        if ov_fallback:
            if pe <= trim_s or ps >= trim_e:
                _record_audit(audit, ps, pe, text, "removed", "overlap_trim")
                continue
            ps = max(ps, trim_s)
            pe = min(pe, trim_e)

        hits = _overlapping_entries(entries, entry_starts, ps, pe)
        if not hits:
            _record_audit(audit, ps, pe, text, "removed", "pad_interior")
            continue

        meta = {
            k: seg[k]
            for k in ("no_speech_prob", "avg_logprob", "compression_ratio")
            if k in seg and seg[k] is not None
        }

        if len(hits) == 1:
            entry = hits[0]
            os_ = base_add + _map_packed_point_in_entry(ps, entry)
            oe_ = base_add + _map_packed_point_in_entry(pe, entry)
            item = {"start": round(os_, 3), "end": round(max(os_, oe_), 3), "text": text}
            item.update(meta)
            mapped_segs.append(item)
            continue

        # Segment spans across one or more 0.60 s silence pads -> split on each EDL entry.
        _record_audit(audit, ps, pe, text, "split", "pad_interior")
        part_words: list[tuple[EDLEntry, list[dict]]] = []
        for entry in hits:
            ews = [
                mw
                for wps, wpe, mw in word_pairs
                if wpe > max(ps, entry.packed_start) and wps < min(pe, entry.packed_end)
            ]
            if ews:
                part_words.append((entry, ews))

        words_match_seg = bool(part_words) and (
            _strip_ws("".join(w["word"] for _, ews in part_words for w in ews)) == _strip_ws(text)
        )
        if words_match_seg:
            for entry, ews in part_words:
                sub_text = _clean_single_line("".join(w["word"] for w in ews))
                if not sub_text:
                    continue
                os_ = max(base_add + entry.orig_start, float(ews[0]["start"]))
                oe_ = min(base_add + entry.orig_end, float(ews[-1]["end"]))
                item = {"start": round(os_, 3), "end": round(max(os_, oe_), 3), "text": sub_text}
                item.update(meta)
                mapped_segs.append(item)
        else:
            # Missing or incomplete word timestamps inside cross-pad segment -> split text proportionally by overlap.
            overlaps = [min(pe, e.packed_end) - max(ps, e.packed_start) for e in hits]
            total_ov = sum(overlaps) or 1.0
            chars = list(text)
            c_idx = 0
            for idx_e, (entry, ov) in enumerate(zip(hits, overlaps)):
                if idx_e == len(hits) - 1:
                    sub_text = _clean_single_line("".join(chars[c_idx:]))
                else:
                    take = max(1, int(round(len(chars) * ov / total_ov))) if c_idx < len(chars) else 0
                    sub_text = _clean_single_line("".join(chars[c_idx : c_idx + take]))
                    c_idx += take
                if not sub_text:
                    continue
                os_ = base_add + _map_packed_point_in_entry(max(ps, entry.packed_start), entry)
                oe_ = base_add + _map_packed_point_in_entry(min(pe, entry.packed_end), entry)
                item = {"start": round(os_, 3), "end": round(max(os_, oe_), 3), "text": sub_text}
                item.update(meta)
                mapped_segs.append(item)

    return mapped_segs, mapped_words


def _is_repeat_loop(text: str) -> bool:
    chars = _strip_ws(text)
    if len(chars) >= MIN_HALLUCINATION_LEN:
        n_unique = len(set(chars))
        if n_unique / len(chars) < MIN_UNIQUE_CHARS_RATIO or n_unique <= 2:
            return True
    # Consecutive n-gram loop check (1..6 chars repeated >= 4 times covering >= 70%).
    n = len(chars)
    if n >= 12:
        for pat_len in range(1, 7):
            if pat_len * 4 > n:
                break
            i = 0
            while i + pat_len <= n:
                pat = chars[i : i + pat_len]
                count = 1
                j = i + pat_len
                while j + pat_len <= n and chars[j : j + pat_len] == pat:
                    count += 1
                    j += pat_len
                if count >= 4 and (count * pat_len) / n >= 0.70:
                    return True
                i = j if count > 1 else i + 1
    return False


def _speech_overlap_and_distance(
    start: float,
    end: float,
    rms: list[float] | None,
    hop_s: float,
    thr: float,
) -> tuple[float, float]:
    """Return (active_overlap_s, midpoint_distance_to_active_s) using hold threshold 0.7 * thr."""
    if not rms or hop_s <= 0:
        return (end - start, 0.0)
    hold_thr = thr * 0.7
    i_lo = max(0, int(math.floor(start / hop_s)))
    i_hi = min(len(rms), int(math.ceil(end / hop_s)))
    overlap_frames = 0
    for i in range(i_lo, i_hi):
        if rms[i] >= hold_thr:
            overlap_frames += 1
    overlap_s = overlap_frames * hop_s
    if overlap_frames > 0:
        return overlap_s, 0.0

    mid_idx = max(0, min(len(rms) - 1, int(round(((start + end) / 2.0) / hop_s))))
    min_dist = len(rms)
    # Expand outward symmetrically for fast lookup.
    for d in range(len(rms)):
        left = mid_idx - d
        right = mid_idx + d
        if left < 0 and right >= len(rms):
            break
        if left >= 0 and rms[left] >= hold_thr:
            min_dist = d
            break
        if right < len(rms) and rms[right] >= hold_thr:
            min_dist = d
            break
    return overlap_s, min_dist * hop_s


def filter_hallucinations(
    segments: list[dict],
    rms: list[float] | None,
    hop_s: float,
    thr: float,
    language: str | None = None,
    explicit_prompt: str | None = None,
    blacklist: set[str] | frozenset[str] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Filter ASR hallucinations combining acoustic energy overlap and segment quality metrics."""
    if not segments:
        return [], []

    bl = {_normalize_text(p) for p in (blacklist if blacklist is not None else KNOWN_HALLUCINATIONS) if _normalize_text(p)}
    prompt_norm = _normalize_text(explicit_prompt) if explicit_prompt else ""
    english = _is_english_lang(language)

    kept: list[dict] = []
    audit: list[dict] = []

    for seg in segments:
        start = float(seg.get("start", 0.0))
        end = float(seg.get("end", start))
        text = str(seg.get("text", "")).strip()
        norm = _normalize_text(text)

        if not norm or _is_punct_only(text):
            _record_audit(audit, start, end, text, "removed", "blacklist" if not norm else "offspeech_energy")
            continue

        reason: str | None = None
        if any(p in norm for p in bl):
            reason = "blacklist"
        elif prompt_norm and len(norm) >= 4 and (
            norm in prompt_norm
            or prompt_norm in norm
            or SequenceMatcher(None, norm, prompt_norm, autojunk=False).ratio() >= 0.75
        ):
            reason = "prompt_echo"
        elif _is_repeat_loop(text):
            reason = "repeat_loop"
        else:
            overlap_s, dist_s = _speech_overlap_and_distance(start, end, rms, hop_s, thr)
            if rms and end > start and len(norm) >= 3 and overlap_s < OFFSPEECH_MAX_OVERLAP_S and dist_s >= OFFSPEECH_MIN_DISTANCE_S:
                reason = "offspeech_energy"
            elif (
                not english
                and not _is_latin_text(text)
                and rms
                and overlap_s < OFFSPEECH_MAX_OVERLAP_S
                and "no_speech_prob" in seg
                and "avg_logprob" in seg
                and len(norm) >= MIN_HALLUC_TEXT_CHARS
                and float(seg.get("no_speech_prob", 0.0) or 0.0) >= NO_SPEECH_PROB_THRESHOLD
                and float(seg.get("avg_logprob", 0.0) or 0.0) <= AVG_LOGPROB_THRESHOLD
            ):
                reason = "quality_metrics_joint"
            else:
                dur = end - start
                density_bar = HALLUC_MIN_CHARS_PER_SEC_EN if _is_latin_text(text) else HALLUC_MIN_CHARS_PER_SEC
                if dur > 0 and dur <= HALLUC_DURATION_S and len(norm) >= HALLUC_MIN_CHARS and (len(norm) / dur) >= density_bar:
                    reason = "density_high"
                elif (
                    not english
                    and not _is_latin_text(text)
                    and dur >= SPARSE_DURATION_S
                    and (len(norm) / dur) < SPARSE_MAX_CHARS_PER_SEC
                ):
                    reason = "density_sparse"

        if reason:
            _record_audit(audit, start, end, text, "removed", reason)
        else:
            kept.append(dict(seg))

    return kept, audit


def apply_t2s(segments: list[dict], words: list[dict], t2s_map: dict[str, str]) -> None:
    """In-place one-to-one Traditional->Simplified mapping keeping char conservation."""
    if not t2s_map:
        return
    table = str.maketrans(t2s_map)
    for seg in segments:
        if "text" in seg and seg["text"]:
            seg["text"] = str(seg["text"]).translate(table)
    for w in words:
        if "word" in w and w["word"]:
            w["word"] = str(w["word"]).translate(table)


def _clamp_segment_words_monotonic(seg_start: float, seg_end: float, words: list[dict], next_seg_start: float | None = None) -> tuple[float, float, list[dict]]:
    if not words:
        return round(seg_start, 3), round(max(seg_start, seg_end), 3), []
    n = len(words)
    eff_end = max(seg_end, seg_start + n * MIN_WORD_DUR_S)
    if next_seg_start is not None and eff_end > next_seg_start and next_seg_start > seg_start:
        eff_end = next_seg_start

    out: list[dict] = []
    # Clamp raw times into [seg_start, eff_end] first.
    raw_bounds: list[list[float]] = []
    for w in words:
        ws = max(seg_start, min(eff_end, float(w.get("start", seg_start))))
        we = max(ws, min(eff_end, float(w.get("end", ws))))
        raw_bounds.append([ws, we])

    # Forward enforce monotonic start and minimum duration.
    cursor = seg_start
    for idx in range(n):
        ws, we = raw_bounds[idx]
        if ws < cursor:
            ws = cursor
        rem_min = (n - 1 - idx) * MIN_WORD_DUR_S
        max_end = eff_end - rem_min
        if we < ws + MIN_WORD_DUR_S:
            we = ws + MIN_WORD_DUR_S
        if we > max_end and max_end >= ws + MIN_WORD_DUR_S:
            we = max_end
        if idx == n - 1 and we > eff_end:
            eff_end = we
        out.append({"word": words[idx]["word"], "start": round(ws, 3), "end": round(max(ws + MIN_WORD_DUR_S, we), 3)})
        cursor = float(out[-1]["end"])

    final_s = float(out[0]["start"])
    final_e = float(out[-1]["end"])
    return round(final_s, 3), round(final_e, 3), out


def _split_word_by_chars(word: dict, cut_len: int) -> tuple[dict, dict]:
    text = str(word["word"])
    stripped = _strip_ws(text)
    total = len(stripped)
    ws = float(word["start"])
    we = float(word["end"])
    dur = max(MIN_WORD_DUR_S * 2, we - ws)
    # Find char index in original text corresponding to cut_len non-ws chars.
    seen = 0
    pos = len(text)
    for i, ch in enumerate(text):
        if not ch.isspace() and ch != "\u200b":
            seen += 1
        if seen == cut_len:
            pos = i + 1
            break
    left_txt = text[:pos].strip() or text[:1]
    right_txt = text[pos:].strip() or text[-1:]
    mid = ws + dur * (cut_len / max(1, total))
    return (
        {"word": left_txt, "start": ws, "end": mid},
        {"word": right_txt, "start": mid, "end": we},
    )


def _calibrate_words_to_text(seg_text: str, seg_start: float, seg_end: float, assigned: list[dict]) -> list[dict]:
    """Ensure whitespace-stripped word concat exactly matches seg_text."""
    target = _strip_ws(seg_text)
    if not target:
        return []
    if assigned and _strip_ws("".join(w["word"] for w in assigned)) == target:
        return [dict(w) for w in assigned]
    # Rebuild proportional single-token fallback over the segment span.
    dur = max(MIN_WORD_DUR_S, seg_end - seg_start)
    # Prefer atomic tokens so English words stay intact.
    tokens: list[str] = []
    pos = 0
    for m in _ATOMIC_RE.finditer(seg_text):
        for ch in seg_text[pos : m.start()]:
            if not ch.isspace() and ch != "\u200b":
                tokens.append(ch)
        tokens.append(m.group(0))
        pos = m.end()
    for ch in seg_text[pos:]:
        if not ch.isspace() and ch != "\u200b":
            tokens.append(ch)
    if not tokens:
        return []
    total_chars = sum(len(t) for t in tokens)
    out: list[dict] = []
    cur = seg_start
    for idx, tok in enumerate(tokens):
        share = dur * (len(tok) / max(1, total_chars))
        nxt = seg_end if idx == len(tokens) - 1 else cur + share
        if nxt < cur + MIN_WORD_DUR_S:
            nxt = cur + MIN_WORD_DUR_S
        out.append({"word": tok, "start": cur, "end": nxt})
        cur = nxt
    return out


def assign_words_to_segments(segments: list[dict], words: list[dict]) -> list[dict]:
    """Assign top-level words to segments using sequential text split first, overlap fallback second.

    Note: parameter order is (segments, words), intentionally reversed from legacy
    _assign_words_to_segments(words, segments).
    """
    if not segments:
        return []

    clean_words = [
        {"word": str(w["word"]), "start": float(w["start"]), "end": float(w["end"])}
        for w in (words or [])
        if _strip_ws(str(w.get("word", "")))
    ]
    segs = [dict(s) for s in segments]

    segs_concat = "".join(_strip_ws(str(s.get("text", ""))) for s in segs)
    words_concat = "".join(_strip_ws(w["word"]) for w in clean_words)

    assigned_lists: list[list[dict] | None] = [None] * len(segs)

    # Path 1: exact sequential character consumption when full stripped text matches.
    if segs_concat and segs_concat == words_concat:
        w_pool = [dict(w) for w in clean_words]
        wi = 0
        for si, seg in enumerate(segs):
            need = len(_strip_ws(str(seg.get("text", ""))))
            bucket: list[dict] = []
            got = 0
            while got < need and wi < len(w_pool):
                cur_w = w_pool[wi]
                w_len = len(_strip_ws(cur_w["word"]))
                if got + w_len <= need:
                    bucket.append(cur_w)
                    got += w_len
                    wi += 1
                else:
                    take = need - got
                    left_w, right_w = _split_word_by_chars(cur_w, take)
                    bucket.append(left_w)
                    w_pool[wi] = right_w
                    got += take
            assigned_lists[si] = bucket
    else:
        # Path 2: monotonic cursor exact-match per segment within [start-1.0, end+1.0].
        wi = 0
        for si, seg in enumerate(segs):
            target = _strip_ws(str(seg.get("text", "")))
            if not target:
                assigned_lists[si] = []
                continue
            ss = float(seg.get("start", 0.0))
            se = float(seg.get("end", ss))
            matched: list[dict] | None = None
            scan_start = wi
            while scan_start < len(clean_words) and clean_words[scan_start]["end"] < ss - 1.0:
                scan_start += 1
            for st in range(scan_start, len(clean_words)):
                if clean_words[st]["start"] > se + 1.0:
                    break
                acc = ""
                for ed in range(st, len(clean_words)):
                    if clean_words[ed]["start"] > se + 1.0:
                        break
                    acc += _strip_ws(clean_words[ed]["word"])
                    if acc == target:
                        matched = [dict(x) for x in clean_words[st : ed + 1]]
                        wi = ed + 1
                        break
                    if len(acc) > len(target) or not target.startswith(acc):
                        break
                if matched is not None:
                    break
            assigned_lists[si] = matched

        # Path 3: max time overlap fallback for unmatched segments.
        unmatched_indices = [i for i, b in enumerate(assigned_lists) if b is None]
        if unmatched_indices:
            fallback_buckets: dict[int, list[dict]] = {i: [] for i in unmatched_indices}
            # Only consider words whose span intersects an unmatched segment window.
            for w in clean_words:
                ws, we = w["start"], w["end"]
                w_mid = (ws + we) / 2.0
                best_si: int | None = None
                best_ov = 0.0
                best_dist = float("inf")
                for si in unmatched_indices:
                    ss = float(segs[si].get("start", 0.0))
                    se = float(segs[si].get("end", ss))
                    ov = min(we, se) - max(ws, ss)
                    s_mid = (ss + se) / 2.0
                    dist = abs(w_mid - s_mid)
                    if ov > best_ov + 1e-9 or (abs(ov - best_ov) <= 1e-9 and ov > 0 and dist < best_dist):
                        best_ov = ov
                        best_dist = dist
                        best_si = si
                if best_si is not None and best_ov > 0:
                    fallback_buckets[best_si].append(dict(w))
                else:
                    # Snap zero-overlap orphan within 0.5 s.
                    nearest_si: int | None = None
                    nearest_gap = 0.5 + 1e-9
                    for si in unmatched_indices:
                        ss = float(segs[si].get("start", 0.0))
                        se = float(segs[si].get("end", ss))
                        gap = ss - we if we < ss else (ws - se if ws > se else 0.0)
                        if gap < nearest_gap:
                            nearest_gap = gap
                            nearest_si = si
                    if nearest_si is not None:
                        fallback_buckets[nearest_si].append(dict(w))
            for si in unmatched_indices:
                assigned_lists[si] = fallback_buckets[si]

    out: list[dict] = []
    for si, seg in enumerate(segs):
        ss = float(seg.get("start", 0.0))
        se = float(seg.get("end", ss))
        text = _clean_single_line(str(seg.get("text", "")))
        bucket = _calibrate_words_to_text(text, ss, se, assigned_lists[si] or [])
        next_ss = float(segs[si + 1].get("start", 0.0)) if si + 1 < len(segs) else None
        cs, ce, clamped_words = _clamp_segment_words_monotonic(ss, se, bucket, next_ss)
        cue = {"start": cs, "end": ce, "text": text, "words": clamped_words}
        out.append(cue)
    return out


def _rebuild_cue_from_words(words: list[dict], *, start_override: float | None = None, end_override: float | None = None) -> dict:
    text = _clean_single_line("".join(str(w["word"]) for w in words))
    s = float(words[0]["start"]) if start_override is None else start_override
    e = float(words[-1]["end"]) if end_override is None else end_override
    return {"start": round(s, 3), "end": round(max(s, e), 3), "text": text, "words": words}


def _has_energy_silence(
    start: float,
    end: float,
    rms: list[float] | None,
    hop_s: float,
    thr: float,
    min_sil_s: float,
) -> bool:
    if not rms or hop_s <= 0 or end <= start:
        return False
    hold_thr = thr * 0.7
    min_frames = max(1, int(round(min_sil_s / hop_s)))
    i_lo = max(0, int(math.floor(start / hop_s)))
    i_hi = min(len(rms), int(math.ceil(end / hop_s)))
    run = 0
    for i in range(i_lo, i_hi):
        if rms[i] < hold_thr:
            run += 1
            if run >= min_frames:
                return True
        else:
            run = 0
    return False


def _hard_split_cue(cue: dict, hard_breaks: list[float], rms: list[float] | None, hop_s: float, thr: float) -> list[dict]:
    words = cue.get("words") or []
    if len(words) <= 1:
        return [cue]

    groups: list[list[dict]] = []
    cur: list[dict] = [words[0]]
    for prev_w, nxt_w in zip(words, words[1:]):
        ps, pe = float(prev_w["start"]), float(prev_w["end"])
        ns, ne = float(nxt_w["start"]), float(nxt_w["end"])
        crosses_hard = any(pe <= hb <= ns or (ps < hb < ne) for hb in hard_breaks)
        gap = ns - pe
        energy_pause = _has_energy_silence(pe, ns, rms, hop_s, thr, HARD_PAUSE_S) if gap >= 0.05 else False
        if crosses_hard or gap >= HARD_PAUSE_S or energy_pause:
            groups.append(cur)
            cur = [nxt_w]
        else:
            cur.append(nxt_w)
    groups.append(cur)
    if len(groups) == 1:
        return [cue]
    return [_rebuild_cue_from_words(g) for g in groups]


def _merge_short_fragments(cues: list[dict], hard_breaks: list[float], rms: list[float] | None, hop_s: float, thr: float, max_line_vw: int) -> list[dict]:
    if len(cues) <= 1:
        return cues
    merged: list[dict] = [cues[0]]
    for cur in cues[1:]:
        prev = merged[-1]
        ps, pe = float(prev["start"]), float(prev["end"])
        cs, ce = float(cur["start"]), float(cur["end"])
        pt = str(prev["text"]).rstrip()
        ct = str(cur["text"]).lstrip()
        gap = cs - pe
        crosses_hard = any(pe - 1e-6 <= hb <= cs + 1e-6 for hb in hard_breaks)
        has_strong_end = bool(pt) and pt[-1] in STRONG_PUNCT
        energy_pause = _has_energy_silence(pe, cs, rms, hop_s, thr, HARD_PAUSE_S) if gap >= 0.05 else False

        p_vw = visual_width(pt)
        c_vw = visual_width(ct)
        p_dur = pe - ps
        c_dur = ce - cs
        need_space = bool(pt and ct and pt[-1].isascii() and pt[-1].isalnum() and ct[0].isascii() and ct[0].isalnum())
        comb_text = (pt + " " + ct) if need_space else (pt + ct)
        comb_vw = visual_width(comb_text)
        comb_dur = ce - ps

        if (
            not crosses_hard
            and not has_strong_end
            and gap <= SHORT_MERGE_GAP_S + 1e-9
            and not energy_pause
            and (
                p_vw <= 4
                or c_vw <= 4
                or (p_vw <= SHORT_MERGE_VW and p_dur < SHORT_MERGE_DUR_S)
                or (c_vw <= SHORT_MERGE_VW and c_dur < SHORT_MERGE_DUR_S)
            )
            and comb_vw <= max_line_vw
            and comb_dur <= MAX_CUE_DUR_S + 1e-9
        ):
            new_words = [dict(w) for w in prev["words"]]
            cur_words = [dict(w) for w in cur["words"]]
            if need_space and cur_words and not cur_words[0]["word"].startswith(" "):
                cur_words[0]["word"] = " " + cur_words[0]["word"]
            new_words.extend(cur_words)
            merged[-1] = {"start": ps, "end": ce, "text": comb_text, "words": new_words}
        else:
            merged.append(cur)
    return merged


def _build_atomic_mask(text: str) -> list[bool]:
    """Return boolean mask of length len(text): True at index i means break between i-1 and i is inside an ASCII atom."""
    inside = [False] * (len(text) + 1)
    for m in _ATOMIC_RE.finditer(text):
        for i in range(m.start() + 1, m.end()):
            inside[i] = True
    return inside


def _unclosed_bracket_penalty(left: str) -> float:
    opens = sum(left.count(c) for c in _OPEN_BRACKETS)
    closes = sum(left.count(c) for c in _CLOSE_BRACKETS)
    return 40.0 if opens > closes else 0.0


def _score_break(
    left_text: str,
    right_text: str,
    left_vw: int,
    target_vw: float,
    gap_s: float,
    is_multi_word_split: bool,
    energy_micro_pause: bool,
) -> float:
    """Higher score is better."""
    score = -abs(left_vw - target_vw) * 1.2
    lt = left_text.rstrip()
    rt = right_text.lstrip()
    if not lt or not rt:
        return -1e9

    last_ch = lt[-1]
    if last_ch in STRONG_PUNCT:
        score += 45.0
    elif last_ch in WEAK_PUNCT:
        score += 30.0
    if gap_s >= MICRO_PAUSE_S or energy_micro_pause:
        score += 22.0

    # Whole-word check for Latin start/end tokens; prefix match for CJK.
    rt_ascii = re.match(r"^[A-Za-z]+", rt)
    lt_ascii = re.search(r"[A-Za-z]+$", lt)
    rt_head = rt_ascii.group(0).lower() if rt_ascii else ""
    lt_tail = lt_ascii.group(0).lower() if lt_ascii else ""

    if any(rt.startswith(p) for p in GOOD_LINE_START):
        score += 12.0
    if any(rt.startswith(p) for p in SEMANTIC_START) and last_ch not in _SEMANTIC_START_BLOCKED_PREFIX:
        score += 10.0

    if rt_head:
        if rt_head in BAD_LINE_START:
            score -= 18.0
    else:
        for b in BAD_LINE_START:
            if not b.isascii() and rt.startswith(b):
                score -= 18.0
                break

    if lt_tail:
        if lt_tail in BAD_LINE_END:
            score -= 18.0
    else:
        for b in BAD_LINE_END:
            if not b.isascii() and lt.endswith(b):
                score -= 18.0
                break

    if not is_multi_word_split:
        score += 6.0  # Prefer word boundaries over splitting inside a multi-char CJK word.
    score -= _unclosed_bracket_penalty(lt)

    if len(_strip_ws(rt)) <= 2:
        score -= 35.0
    if len(_strip_ws(lt)) <= 2:
        score -= 25.0
    return score


def _expand_word_boundaries(words: list[dict], atomic_mask: list[bool]) -> tuple[list[tuple[int, int, int, bool]], str]:
    """Return candidate split descriptors: (word_idx, char_offset_in_word, char_pos_in_text, is_inside_word)."""
    text = "".join(str(w["word"]) for w in words)
    candidates: list[tuple[int, int, int, bool]] = []
    pos = 0
    for wi, w in enumerate(words):
        wt = str(w["word"])
        if wi > 0 and pos < len(atomic_mask) and not atomic_mask[pos]:
            candidates.append((wi, 0, pos, False))
        # Allow splitting inside multi-char non-ASCII words as fallback.
        for ci in range(1, len(wt)):
            gpos = pos + ci
            if gpos < len(atomic_mask) and not atomic_mask[gpos]:
                # Avoid splitting punctuation off its preceding char.
                if wt[ci] in STRONG_PUNCT or wt[ci] in WEAK_PUNCT:
                    continue
                candidates.append((wi, ci, gpos, True))
        pos += len(wt)
    return candidates, text


def _apply_split_at(words: list[dict], wi: int, ci: int, audit: list[dict] | None) -> tuple[list[dict], list[dict]]:
    if ci == 0:
        return [dict(w) for w in words[:wi]], [dict(w) for w in words[wi:]]
    target_w = words[wi]
    wt = str(target_w["word"])
    ws, we = float(target_w["start"]), float(target_w["end"])
    dur = max(MIN_WORD_DUR_S * 2, we - ws)
    l_vw = visual_width(wt[:ci])
    r_vw = visual_width(wt[ci:])
    mid = ws + dur * (l_vw / max(1, l_vw + r_vw))
    lw = {"word": wt[:ci], "start": ws, "end": mid}
    rw = {"word": wt[ci:], "start": mid, "end": we}
    _record_audit(audit, ws, we, wt, "split", "ratio_time_fallback")
    return [dict(w) for w in words[:wi]] + [lw], [rw] + [dict(w) for w in words[wi + 1 :]]


def _split_overlong_cue(
    cue: dict,
    max_line_vw: int,
    rms: list[float] | None,
    hop_s: float,
    thr: float,
    audit: list[dict] | None,
) -> list[dict]:
    words = [dict(w) for w in cue["words"]]
    text = _clean_single_line("".join(w["word"] for w in words))
    total_vw = visual_width(text)
    if total_vw <= max_line_vw:
        return [cue]

    atomic_mask = _build_atomic_mask(text)
    # Check if there is any legal non-atomic split point at all.
    all_cands, _ = _expand_word_boundaries(words, atomic_mask)
    if not all_cands:
        _record_audit(audit, float(cue["start"]), float(cue["end"]), text, "clamped", "overlong_atom_kept")
        return [cue]

    pieces: list[list[dict]] = []
    remaining = words

    while remaining:
        rem_text = _clean_single_line("".join(w["word"] for w in remaining))
        rem_vw = visual_width(rem_text)
        if rem_vw <= max_line_vw:
            pieces.append(remaining)
            break

        k = math.ceil(rem_vw / max_line_vw)
        target_vw = rem_vw / max(2, k)
        mask = _build_atomic_mask(rem_text)
        cands, raw_text = _expand_word_boundaries(remaining, mask)
        if not cands:
            _record_audit(
                audit,
                float(remaining[0]["start"]),
                float(remaining[-1]["end"]),
                rem_text,
                "clamped",
                "overlong_atom_kept",
            )
            pieces.append(remaining)
            break

        def _eval_cands(pool: list[tuple[int, int, int, bool]]) -> tuple[int, int] | None:
            best_score = -1e12
            best_pair: tuple[int, int] | None = None
            for wi, ci, gpos, inside_w in pool:
                left_t = raw_text[:gpos].rstrip()
                right_t = raw_text[gpos:].lstrip()
                l_vw = visual_width(left_t)
                r_vw = visual_width(right_t)
                if l_vw <= 0 or r_vw <= 0:
                    continue
                if l_vw > max_line_vw:
                    continue
                gap_s = 0.0
                e_pause = False
                if ci == 0 and wi > 0:
                    pe = float(remaining[wi - 1]["end"])
                    ns = float(remaining[wi]["start"])
                    gap_s = ns - pe
                    e_pause = _has_energy_silence(pe, ns, rms, hop_s, thr, MICRO_PAUSE_S) if gap_s >= 0.02 else False
                sc = _score_break(left_t, right_t, l_vw, target_vw, gap_s, inside_w, e_pause)
                if sc > best_score:
                    best_score = sc
                    best_pair = (wi, ci)
            return best_pair

        # Prefer word boundaries within target +/- 8 vw first.
        in_win_word = [c for c in cands if not c[3] and abs(visual_width(raw_text[: c[2]].rstrip()) - target_vw) <= SPLIT_WINDOW_VW]
        chosen = _eval_cands(in_win_word) if in_win_word else None
        if chosen is None:
            word_only = [c for c in cands if not c[3] and visual_width(raw_text[: c[2]].rstrip()) <= max_line_vw]
            chosen = _eval_cands(word_only) if word_only else None
        if chosen is None:
            in_win_any = [c for c in cands if abs(visual_width(raw_text[: c[2]].rstrip()) - target_vw) <= SPLIT_WINDOW_VW]
            chosen = _eval_cands(in_win_any) if in_win_any else None
        if chosen is None:
            fit_any = [c for c in cands if visual_width(raw_text[: c[2]].rstrip()) <= max_line_vw]
            chosen = _eval_cands(fit_any) if fit_any else None
        if chosen is None:
            # All legal split points exceed max_line_vw because the leading atom itself is overlong.
            first_cand = min((c for c in cands if not c[3]), key=lambda c: c[2], default=cands[0])
            _record_audit(
                audit,
                float(remaining[0]["start"]),
                float(remaining[-1]["end"]),
                raw_text[: first_cand[2]].strip(),
                "clamped",
                "overlong_atom_kept",
            )
            chosen = (first_cand[0], first_cand[1])

        left_ws, right_ws = _apply_split_at(remaining, chosen[0], chosen[1], audit)
        pieces.append(left_ws)
        remaining = right_ws

    # Fold 1-2 Unicode char trailing orphan if possible without exceeding max_line_vw.
    if len(pieces) >= 2:
        last_txt = _strip_ws("".join(w["word"] for w in pieces[-1]))
        if 1 <= len(last_txt) <= 2:
            comb_txt = _clean_single_line("".join(w["word"] for w in (pieces[-2] + pieces[-1])))
            if visual_width(comb_txt) <= max_line_vw:
                pieces[-2] = pieces[-2] + pieces[-1]
                pieces.pop()
            else:
                # Re-balance last two pieces together.
                combined = pieces[-2] + pieces[-1]
                c_txt = _clean_single_line("".join(w["word"] for w in combined))
                c_mask = _build_atomic_mask(c_txt)
                c_cands, c_raw = _expand_word_boundaries(combined, c_mask)
                c_vw = visual_width(c_txt)
                best_bal: tuple[int, int] | None = None
                best_bal_diff = float("inf")
                for wi, ci, gpos, inside_w in c_cands:
                    if inside_w:
                        continue
                    lt = c_raw[:gpos].rstrip()
                    rt = c_raw[gpos:].lstrip()
                    lw, rw = visual_width(lt), visual_width(rt)
                    if lw <= max_line_vw and rw <= max_line_vw and len(_strip_ws(rt)) > 2 and len(_strip_ws(lt)) > 2:
                        diff = abs(lw - c_vw / 2.0)
                        if diff < best_bal_diff:
                            best_bal_diff = diff
                            best_bal = (wi, ci)
                if best_bal is not None:
                    l_ws, r_ws = _apply_split_at(combined, best_bal[0], best_bal[1], audit)
                    pieces[-2] = l_ws
                    pieces[-1] = r_ws

    return [_rebuild_cue_from_words(p) for p in pieces if p]


def _normalize_cues_timeline(cues: list[dict]) -> list[dict]:
    """Enforce single-line, millisecond rounding, monotonic words, end > start, and ±0.1 s uniqueness."""
    if not cues:
        return []
    out: list[dict] = []
    prev_end = 0.0
    prev_start = -1.0

    for idx, cue in enumerate(cues):
        text = _clean_single_line(str(cue.get("text", "")))
        if not text:
            continue
        raw_words = [dict(w) for w in (cue.get("words") or []) if _strip_ws(str(w.get("word", "")))]
        # Strip any newlines inside individual words too.
        for w in raw_words:
            w["word"] = _clean_single_line(str(w["word"]))
        if not raw_words:
            continue

        cs = max(prev_end, round(float(cue.get("start", raw_words[0]["start"])), 3))
        ce = max(cs + MIN_WORD_DUR_S, round(float(cue.get("end", raw_words[-1]["end"])), 3))

        # Ensure word timestamps are millisecond-rounded, monotonic, and each >= 10 ms.
        n = len(raw_words)
        w_cursor = cs
        norm_words: list[dict] = []
        for wi, w in enumerate(raw_words):
            ws = max(w_cursor, round(float(w.get("start", w_cursor)), 3))
            we = max(round(ws + MIN_WORD_DUR_S, 3), round(float(w.get("end", ws + MIN_WORD_DUR_S)), 3))
            norm_words.append({"word": w["word"], "start": round(ws, 3), "end": round(we, 3)})
            w_cursor = round(we, 3)

        # Ensure cue start == words[0].start and cue end == words[-1].end.
        cs = norm_words[0]["start"]
        ce = norm_words[-1]["end"]

        # Enforce minimum cue duration (0.120 s) when next cue permits (or slightly advance).
        target_min_end = round(cs + MIN_CUE_DUR_S, 3)
        if ce < target_min_end:
            next_hint = round(float(cues[idx + 1]["start"]), 3) if idx + 1 < len(cues) else target_min_end
            if next_hint >= target_min_end:
                ce = target_min_end
                norm_words[-1]["end"] = ce
            elif idx + 1 < len(cues):
                # Guarantee uniqueness vs previous cue in ±0.1 s tolerance window.
                ce = round(max(ce, norm_words[-1]["end"]), 3)

        # Guarantee distinct (start, end) from previous cue beyond ±0.1 s without squeezing next cue.
        if prev_start >= 0.0 and abs(cs - prev_start) <= 0.101 and abs(ce - prev_end) <= 0.101:
            next_hint = round(float(cues[idx + 1]["start"]), 3) if idx + 1 < len(cues) else None
            target_ce = round(prev_end + 0.120, 3)
            if next_hint is None or target_ce <= next_hint:
                ce = target_ce
                norm_words[-1]["end"] = ce
            elif next_hint > ce:
                ce = next_hint
                norm_words[-1]["end"] = ce

        out.append({"start": round(cs, 3), "end": round(ce, 3), "text": text, "words": norm_words})
        prev_start = round(cs, 3)
        prev_end = round(ce, 3)

    return out


def segment_single_line(
    segments: list[dict],
    hard_breaks: list[float],
    rms: list[float] | None,
    hop_s: float,
    thr: float,
    max_line_vw: int = DEFAULT_MAX_LINE_VW,
    audit: list[dict] | None = None,
) -> list[dict]:
    """Produce strict single-line cues using balanced greedy splitting and atomic protection."""
    if not segments:
        return []
    hb = sorted(float(x) for x in (hard_breaks or []))

    # 1. Hard-split on EDL hard breaks and >= 0.45 s pauses.
    stage1: list[dict] = []
    for seg in segments:
        stage1.extend(_hard_split_cue(seg, hb, rms, hop_s, thr))

    # 2. Constrained short fragment merge.
    stage2 = _merge_short_fragments(stage1, hb, rms, hop_s, thr, max_line_vw)

    # 3. Balanced greedy split on overlong cues.
    stage3: list[dict] = []
    for cue in stage2:
        stage3.extend(_split_overlong_cue(cue, max_line_vw, rms, hop_s, thr, audit))

    # 4. Normalize single-line text, ms precision, word bounds, and uniqueness.
    return _normalize_cues_timeline(stage3)


def _format_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hrs, rem = divmod(ms_total, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def _atomic_write_text(path: Path, content: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    try:
        with open(fs_path(tmp), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(fs_path(tmp), fs_path(p))
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def validate_words_json_contract(cues: list[dict]) -> None:
    """Enforce the 6 hard assertions for top-level list[dict] .words.json contract."""
    if not isinstance(cues, list):
        raise ValueError("words.json top-level must be a list of dicts")

    for i, cue in enumerate(cues):
        if not isinstance(cue, dict):
            raise ValueError(f"cue {i} must be a dict")
        text = cue.get("text", "")
        if not isinstance(text, str) or "\n" in text or "\r" in text:
            raise ValueError(f"cue {i} text must be a single-line string")
        cs = cue.get("start")
        ce = cue.get("end")
        if not isinstance(cs, (int, float)) or not isinstance(ce, (int, float)):
            raise ValueError(f"cue {i} start/end must be numeric")
        if not (math.isfinite(cs) and math.isfinite(ce)) or ce <= cs:
            raise ValueError(f"cue {i} must satisfy start < end")

        words = cue.get("words")
        if not isinstance(words, list) or not words:
            raise ValueError(f"cue {i} must contain non-empty words list")
        for j, w in enumerate(words):
            wt = w.get("word")
            if not isinstance(wt, str) or wt.strip() == "":
                raise ValueError(f"cue {i} word {j} must be non-empty")
            ws = w.get("start")
            we = w.get("end")
            if not isinstance(ws, (int, float)) or not isinstance(we, (int, float)):
                raise ValueError(f"cue {i} word {j} timestamps must be numeric")
            if not (cs - 1e-6 <= ws < we <= ce + 1e-6):
                raise ValueError(f"cue {i} word {j} violates seg.start <= start < end <= seg.end ({cs}, {ws}, {we}, {ce})")

        if _strip_ws("".join(w["word"] for w in words)) != _strip_ws(text):
            raise ValueError(f"cue {i} word concat does not match text")

    # Uniqueness within ±0.1 s tolerance window for downstream word-level cue matching.
    for i, a in enumerate(cues):
        matches = sum(
            1
            for b in cues
            if abs(float(b["start"]) - float(a["start"])) <= 0.1
            and abs(float(b["end"]) - float(a["end"])) <= 0.1
        )
        if matches != 1:
            raise ValueError(f"cue {i} collides with another cue within ±0.1 s window (matches={matches})")


def write_srt(cues: list[dict], path: Path) -> None:
    """Write strict single-line UTF-8 no-BOM SRT atomically."""
    blocks: list[str] = []
    for idx, cue in enumerate(cues, 1):
        text = str(cue["text"])
        if "\n" in text or "\r" in text:
            raise ValueError(f"SRT cue {idx} contains newline: {text!r}")
        cs = float(cue["start"])
        ce = float(cue["end"])
        if ce <= cs:
            raise ValueError(f"SRT cue {idx} has non-positive duration: {cs} -> {ce}")
        blocks.append(f"{idx}\n{_format_srt_time(cs)} --> {_format_srt_time(ce)}\n{text}\n")
    content = "\n".join(blocks)
    _atomic_write_text(Path(path), content)


def write_words_json(cues: list[dict], path: Path) -> None:
    """Validate and atomically write top-level list[dict] .words.json (UTF-8 no BOM)."""
    validate_words_json_contract(cues)
    payload = [
        {
            "start": round(float(c["start"]), 3),
            "end": round(float(c["end"]), 3),
            "text": str(c["text"]),
            "words": [
                {
                    "word": str(w["word"]),
                    "start": round(float(w["start"]), 3),
                    "end": round(float(w["end"]), 3),
                }
                for w in c["words"]
            ],
        }
        for c in cues
    ]
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(Path(path), content)
