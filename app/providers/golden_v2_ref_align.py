"""Reference-transcript-first alignment & large-gap patching for Golden V2.

When a folder already contains a human-polished transcript (high punctuation
density), preserve its fluent wording, only patch large missing speech blocks
from Gemini Primary (>= 40 chars), and align directly to Chirp 3 word timings
so the resulting .srt and .txt stay 100% consistent.
"""
from __future__ import annotations

import difflib
import re
from typing import Any

_PUNCT_RE = re.compile(r"[，。！？、；：「」『』（）]")


def punctuation_density(text: str) -> float:
    non_ws = re.sub(r"\s+", "", text or "")
    if not non_ws:
        return 0.0
    return len(_PUNCT_RE.findall(non_ws)) / len(non_ws)


def is_polished_transcript(ref_text: str, *, min_density: float = 0.06) -> bool:
    return punctuation_density(ref_text) >= min_density


def _norm_with_map(text: str) -> tuple[str, list[int]]:
    chars: list[str] = []
    idx_map: list[int] = []
    for i, ch in enumerate(text):
        if ch.isalnum():
            chars.append(ch.lower())
            idx_map.append(i)
    return "".join(chars), idx_map


def extract_matching_slice(ref_text: str, gem_text: str) -> str:
    """If ref_text is a multi-part combined file, slice out the span matching gem_text."""
    rn, rmap = _norm_with_map(ref_text)
    gn, _ = _norm_with_map(gem_text)
    if not rn or not gn or len(rn) <= len(gn) * 1.35:
        return ref_text
    sm = difflib.SequenceMatcher(None, rn, gn, autojunk=False)
    blocks = [b for b in sm.get_matching_blocks() if b.size >= 15]
    if not blocks:
        return ref_text
    start_r = rmap[blocks[0].a]
    end_r = rmap[min(len(rmap) - 1, blocks[-1].a + blocks[-1].size - 1)] + 1
    # Expand to paragraph/line boundaries
    line_start = ref_text.rfind("\n", 0, start_r)
    line_end = ref_text.find("\n", end_r)
    s_pos = 0 if line_start == -1 else line_start + 1
    e_pos = len(ref_text) if line_end == -1 else line_end
    return ref_text[s_pos:e_pos].strip()


def patch_large_gaps(
    ref_text: str, gem_text: str, *, min_gap_chars: int = 40,
) -> tuple[str, list[dict[str, Any]]]:
    """Patch only large missing speech blocks (>= min_gap_chars) from gem_text into ref_text."""
    rn, rmap = _norm_with_map(ref_text)
    gn, gmap = _norm_with_map(gem_text)
    if not rn or not gn:
        return ref_text, []
    sm = difflib.SequenceMatcher(None, rn, gn, autojunk=False)
    insertions: list[tuple[int, str, dict[str, Any]]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("insert", "replace") and (j2 - j1) >= min_gap_chars and (i2 - i1) <= 5:
            raw_gem = gem_text[gmap[j1]:gmap[j2 - 1] + 1].strip()
            ref_pos = rmap[i2] if i2 < len(rmap) else len(ref_text)
            insertions.append((ref_pos, raw_gem, {"gem_chars": j2 - j1, "ref_pos": ref_pos, "text": raw_gem}))
    if not insertions:
        return ref_text, []
    out = ref_text
    patches: list[dict[str, Any]] = []
    for ref_pos, raw_gem, meta in sorted(insertions, key=lambda x: x[0], reverse=True):
        out = out[:ref_pos] + f"\n{raw_gem}\n" + out[ref_pos:]
        patches.append(meta)
    patches.reverse()
    return out, patches


def _fmt_ts(ms: int) -> str:
    h = ms // 3600000
    m = (ms % 3600000) // 60000
    s = (ms % 60000) // 1000
    r = ms % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{r:03d}"


def split_cues(text: str, max_len: int = 28) -> list[str]:
    raw_clauses = [c.strip() for c in re.split(r"(?<=[。！？，、；：\n])", text) if c.strip()]
    cues: list[str] = []
    buf = ""
    for cl in raw_clauses:
        if len(buf) + len(cl) <= max_len:
            buf += cl
        else:
            if buf:
                cues.append(buf)
            while len(cl) > max_len:
                cues.append(cl[:max_len])
                cl = cl[max_len:]
            buf = cl
    if buf:
        cues.append(buf)
    return cues


def build_chirp_aligned_srt(
    text: str, chirp_words: list[dict[str, Any]], duration_ms: int, *, max_cue_len: int = 28,
) -> tuple[str, int]:
    cues = split_cues(text, max_len=max_cue_len)
    cue_chars: list[str] = []
    cue_spans: list[tuple[int, int]] = []
    for cue in cues:
        s_idx = len(cue_chars)
        for ch in cue:
            if ch.isalnum():
                cue_chars.append(ch.lower())
        cue_spans.append((s_idx, len(cue_chars)))

    chirp_chars: list[str] = []
    chirp_word_idx: list[int] = []
    for wi, w in enumerate(chirp_words):
        for ch in w["word"]:
            if ch.isalnum():
                chirp_chars.append(ch.lower())
                chirp_word_idx.append(wi)

    cue_str, chirp_str = "".join(cue_chars), "".join(chirp_chars)
    sm = difflib.SequenceMatcher(None, cue_str, chirp_str, autojunk=False)
    c2w: list[int | None] = [None] * len(cue_str)
    for a, b, size in sm.get_matching_blocks():
        for k in range(size):
            c2w[a + k] = chirp_word_idx[b + k]
    last_w = 0
    for i in range(len(c2w)):
        if c2w[i] is not None:
            last_w = c2w[i]  # type: ignore[assignment]
        else:
            c2w[i] = last_w

    out: list[str] = []
    prev_end = 0
    total_c = max(len(cue_str), 1)
    for idx, (cue, (s_i, e_i)) in enumerate(zip(cues, cue_spans), 1):
        if s_i < e_i and c2w and chirp_words:
            w0 = chirp_words[c2w[s_i]]  # type: ignore[index]
            w1 = chirp_words[c2w[e_i - 1]]  # type: ignore[index]
            t0 = max(prev_end, int(w0["start_ms"]))
            t1 = max(t0 + 400, int(w1["end_ms"]))
        else:
            t0 = max(prev_end, int(duration_ms * (s_i / total_c)))
            t1 = max(t0 + 500, int(duration_ms * (e_i / total_c)))
        prev_end = t1
        out.append(f"{idx}\n{_fmt_ts(t0)} --> {_fmt_ts(t1)}\n{cue}\n")
    return "\n".join(out), len(cues)
