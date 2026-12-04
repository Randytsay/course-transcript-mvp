"""Reference-transcript-first alignment & large-gap patching for Golden V2.

Implements Traditional Chinese subtitle best practices (Netflix-aligned):
- Single-line cue <= 16 chars, split on semantic/lexical boundaries (no mid-word cuts)
- Subtitle punctuation cleanup (strip trailing comma/period, keep ? ! quotes)
- Linear anchor interpolation between Chirp 3 word timings
- Duration clamped to [1.0s, 7.0s] with CPS-aware minimum floor
"""
from __future__ import annotations

import difflib
import re
from typing import Any

_PUNCT_RE = re.compile(r"[，。！？、；：「」『』（）]")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[。！？，、；：\n])|(?=——)|(?<=……)")
_SEMANTIC_BREAK_RE = re.compile(
    r"(可是|所以|因為|如果|但是|而且|然後|不過|還是|就是|只要|除非|雖然|否則|其實|另外|接著|首先|最後|我們|大家|這個|那個|什麼|怎麼|為什麼)"
)
_PARTICLE_BREAK_RE = re.compile(r"(?<=[的了嗎呢吧啊哦嘛呢著過])")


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


def _clean_cue_punctuation(cue: str) -> str:
    """Netflix-style Traditional Chinese subtitle punctuation cleanup."""
    s = cue.strip()
    s = re.sub(r"[，、；：]+", " ", s)
    s = re.sub(r"[。]+$", "", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


def _split_long_clause(clause: str, max_len: int) -> list[str]:
    """Split a clause > max_len at semantic/particle boundaries, avoiding tiny orphans."""
    parts: list[str] = []
    rem = clause.strip()
    while len(rem) > max_len:
        window = rem[:max_len + 1]
        cut = -1
        # 1. Prefer semantic/conjunction break between pos 5..max_len
        for m in _SEMANTIC_BREAK_RE.finditer(window):
            if 5 <= m.start() <= max_len:
                cut = m.start()
        # 2. Next prefer particle boundary (的/了/嗎/...) between pos 5..max_len
        if cut == -1:
            for m in _PARTICLE_BREAK_RE.finditer(window):
                if 5 <= m.start() <= max_len:
                    cut = m.start()
        # 3. Fallback: space boundary or balanced split near half (never leave <=3 char tail)
        if cut == -1:
            sp = window.rfind(" ", 5, max_len + 1)
            if sp != -1:
                cut = sp
            elif len(rem) <= max_len * 2:
                cut = (len(rem) + 1) // 2
            else:
                cut = max_len
        head = rem[:cut].strip()
        tail = rem[cut:].strip()
        if head:
            parts.append(head)
        rem = tail
    if rem:
        parts.append(rem)
    return parts


def split_cues(text: str, max_len: int = 16) -> list[str]:
    raw_clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c and c.strip()]
    atomic: list[str] = []
    for cl in raw_clauses:
        cleaned = _clean_cue_punctuation(cl)
        if not cleaned:
            continue
        if len(cleaned) <= max_len:
            atomic.append(cleaned)
        else:
            atomic.extend(_split_long_clause(cleaned, max_len))

    # Merge tiny <= 4 char fragments with previous cue if combined <= max_len + 2
    cues: list[str] = []
    for seg in atomic:
        if cues and len(seg) <= 4 and len(cues[-1]) + 1 + len(seg) <= max_len + 2:
            cues[-1] = f"{cues[-1]} {seg}"
        elif cues and len(cues[-1]) + 1 + len(seg) <= max_len and not cues[-1].endswith(("？", "！")):
            cues[-1] = f"{cues[-1]} {seg}"
        else:
            cues.append(seg)
    return [c for c in cues if c]


def build_chirp_aligned_srt(
    text: str, chirp_words: list[dict[str, Any]], duration_ms: int, *, max_cue_len: int = 16,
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
    chirp_times: list[tuple[int, int]] = []
    for w in chirp_words:
        s_ms, e_ms = int(w["start_ms"]), int(w["end_ms"])
        chars = [ch.lower() for ch in w["word"] if ch.isalnum()]
        n = len(chars)
        for k, ch in enumerate(chars):
            cs = s_ms + int((e_ms - s_ms) * (k / max(n, 1)))
            ce = s_ms + int((e_ms - s_ms) * ((k + 1) / max(n, 1)))
            chirp_chars.append(ch)
            chirp_times.append((cs, max(cs + 1, ce)))

    cue_str, chirp_str = "".join(cue_chars), "".join(chirp_chars)
    n_c = len(cue_str)
    anchors: list[tuple[int, int, int]] = []  # (cue_pos, start_ms, end_ms)
    if n_c and chirp_str:
        sm = difflib.SequenceMatcher(None, cue_str, chirp_str, autojunk=False)
        for a, b, size in sm.get_matching_blocks():
            if size >= 2:
                anchors.append((a, chirp_times[b][0], chirp_times[b][1]))
                anchors.append((a + size - 1, chirp_times[b + size - 1][0], chirp_times[b + size - 1][1]))

    # Linearly interpolate timestamps across all cue_str positions
    pos_start = [0] * max(n_c, 1)
    pos_end = [0] * max(n_c, 1)
    if anchors:
        anchors.sort(key=lambda x: x[0])
        # Dedup monotonic anchors
        dedup: list[tuple[int, int, int]] = []
        for pos, ts, te in anchors:
            if not dedup or (pos > dedup[-1][0] and ts >= dedup[-1][1]):
                dedup.append((pos, ts, te))
        # Extrapolate before first anchor and after last anchor
        first_p, first_s, first_e = dedup[0]
        for i in range(0, first_p + 1):
            frac = i / max(first_p, 1)
            pos_start[i] = int(first_s * frac)
            pos_end[i] = max(pos_start[i] + 10, int(first_e * frac))
        for (p0, s0, e0), (p1, s1, e1) in zip(dedup, dedup[1:]):
            span = max(p1 - p0, 1)
            for i in range(p0, p1 + 1):
                frac = (i - p0) / span
                pos_start[i] = int(s0 + (s1 - s0) * frac)
                pos_end[i] = max(pos_start[i] + 10, int(e0 + (e1 - e0) * frac))
        last_p, last_s, last_e = dedup[-1]
        tail_span = max((n_c - 1) - last_p, 1)
        for i in range(last_p, n_c):
            frac = (i - last_p) / tail_span
            pos_start[i] = int(last_s + (max(duration_ms - 500, last_s) - last_s) * frac)
            pos_end[i] = max(pos_start[i] + 10, int(last_e + (duration_ms - last_e) * frac))
    else:
        for i in range(n_c):
            pos_start[i] = int(duration_ms * (i / max(n_c, 1)))
            pos_end[i] = int(duration_ms * ((i + 1) / max(n_c, 1)))

    out: list[str] = []
    prev_end = 0
    for idx, (cue, (s_i, e_i)) in enumerate(zip(cues, cue_spans), 1):
        char_len = max(len(re.sub(r"\s+", "", cue)), 1)
        min_dur = max(1000, int(char_len / 13.0 * 1000))
        if s_i < e_i and n_c:
            raw_t0 = pos_start[s_i]
            raw_t1 = pos_end[e_i - 1]
        else:
            raw_t0 = prev_end
            raw_t1 = prev_end + min_dur
        t0 = max(prev_end, raw_t0)
        t1 = max(t0 + min_dur, raw_t1)
        if t1 - t0 > 7000:
            t1 = t0 + min(7000, max(2500, int(char_len / 8.0 * 1000)))
        prev_end = t1
        out.append(f"{idx}\n{_fmt_ts(t0)} --> {_fmt_ts(t1)}\n{cue}\n")
    return "\n".join(out), len(cues)
