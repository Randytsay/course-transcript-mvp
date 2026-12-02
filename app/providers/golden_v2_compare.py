"""Provider-free bounded textual comparison grounded only in Chirp word times.

Long recordings use unique monotonic exact-text anchors. No Gemini timecodes
are generated, and ambiguous spans require acoustic/manual review.
"""
from __future__ import annotations

import hashlib
from difflib import SequenceMatcher
import unicodedata
from typing import Any


class AlignmentNeedsReview(RuntimeError):
    pass


def _letters(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    return "".join(c.casefold() for c in normalized if unicodedata.category(c)[0] in {"L", "N"})


def _anchors(source: str, target: str, limit: int) -> list[tuple[int, int, int]]:
    """Accept only unique exact strings occurring in increasing source order."""
    if max(len(source), len(target)) <= limit or source == target:
        return []
    anchor_size = min(32, max(8, limit // 8))
    step = max(1, limit // 3)
    anchors: list[tuple[int, int, int]] = []
    last_a = last_b = 0
    for guess in range(step, len(source) - anchor_size + 1, step):
        for a in range(max(last_a, guess - step // 2),
                       min(len(source) - anchor_size + 1, guess + step // 2),
                       max(1, anchor_size // 2)):
            phrase = source[a:a + anchor_size]
            if source.find(phrase) != source.rfind(phrase):
                continue
            b = target.find(phrase)
            if b < last_b or target.rfind(phrase) != b:
                continue
            if max(a - last_a, b - last_b) > limit:
                continue
            anchors.append((a, b, anchor_size))
            last_a, last_b = a + anchor_size, b + anchor_size
            break
    return anchors




_VARIANT_GROUPS = (
    frozenset("他她它牠"),
    frozenset("你妳"),
    frozenset("台臺"),
    frozenset("糖醣"),
    frozenset("粘黏"),
    frozenset("复復"),
    frozenset("裡裏"),
    frozenset("為爲"),
    frozenset("著着"),
    frozenset("群羣"),
    frozenset("線綫"),
    frozenset("峰峯"),
    frozenset("略畧"),
    frozenset("匯滙"),
    frozenset("衛衞"),
    frozenset("啟啓"),
    frozenset("酰醯"),
    frozenset("升昇"),
    frozenset("佔占"),
    frozenset("雇僱"),
    frozenset("才纔"),
    frozenset("只祇"),
    frozenset("準准"),
    frozenset("註注"),
    frozenset("劃划"),
    frozenset("秘祕"),
    frozenset("夠够"),
    frozenset("淨凈"),
    frozenset("沉沈"),
    frozenset("胜勝"),
    frozenset("的得地"),
    frozenset("了啦"),
    frozenset("兇凶"),
    frozenset("淀澱"),
    frozenset("回迴"),
    frozenset("系係"),
    frozenset("發髮"),
    frozenset("涵含"),
)
_VARIANT_MAP = {ch: sorted(group)[0] for group in _VARIANT_GROUPS for ch in group}
_FILLER_CHARS = frozenset("呃額啊阿哎唉誒欸喔哦噢嗯唔呀呢吧嘛啦耶呵嘿哼嗨喂好唷哈")
_TRIVIAL_SINGLE_CHARS = _FILLER_CHARS | frozenset("的了就是一子那這也都說來去嗎")



_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_to_int(text: str) -> str | None:
    if not text:
        return None
    if text.isdigit():
        return str(int(text))
    if text == "十":
        return "10"
    if len(text) == 1 and text in _CN_DIGITS:
        return str(_CN_DIGITS[text])
    if "十" in text and len(text) <= 3:
        parts = text.split("十")
        if len(parts) == 2:
            tens = 1 if parts[0] == "" else _CN_DIGITS.get(parts[0])
            ones = 0 if parts[1] == "" else _CN_DIGITS.get(parts[1])
            if tens is not None and ones is not None:
                return str(tens * 10 + ones)
    return None


def _canon_variants(text: str) -> str:
    return "".join(_VARIANT_MAP.get(ch, ch) for ch in text)


def _strip_fillers(text: str) -> str:
    return "".join(ch for ch in text if ch not in _FILLER_CHARS)


def _is_trivial_candidate(item: dict[str, Any]) -> bool:
    """Return True for orthographic variants, fillers, and 1-char particle noise."""
    if item.get("kind") == "UNANCHORED_LONG_SPAN":
        return False
    a = str(item.get("chirp_normalized_excerpt", ""))
    b = str(item.get("gemini_normalized_excerpt", ""))
    if not a and not b:
        return True
    if a and b:
        if _canon_variants(a) == _canon_variants(b):
            return True
        na, nb = _cn_to_int(a), _cn_to_int(b)
        if na is not None and na == nb:
            return True
        if all(ch in _FILLER_CHARS for ch in a) and all(ch in _FILLER_CHARS for ch in b):
            return True
        sa, sb = _strip_fillers(a), _strip_fillers(b)
        if sa and sb and _canon_variants(sa) == _canon_variants(sb):
            return True
        return False
    non_empty = a or b
    if len(non_empty) == 1 and non_empty in _TRIVIAL_SINGLE_CHARS:
        return True
    if len(non_empty) <= 3 and all(ch in _FILLER_CHARS for ch in non_empty):
        return True
    return False


def compare_gemini_chirp(
    gemini_text: str, chirp_words: list[dict[str, Any]], *,
    max_characters: int = 12000, source_sha256: str | None = None,
) -> dict[str, Any]:
    """Return review candidates with source_time_* as real Chirp milliseconds.

    Insertions and unanchored spans receive null times; other times cite word
    hashes. Textual matching is never an acoustic-completeness assertion.
    """
    if not gemini_text.strip() or not chirp_words or max_characters < 64:
        raise AlignmentNeedsReview("empty evidence or invalid comparison bound")
    source_chars: list[str] = []
    word_by_char: list[int] = []
    last_end = -1
    for i, word in enumerate(chirp_words):
        start, end = int(word["start_ms"]), int(word["end_ms"])
        if start < 0 or end <= start or start < last_end:
            raise AlignmentNeedsReview("invalid or nonmonotonic Chirp timing")
        last_end = end
        for ch in _letters(str(word.get("word", ""))):
            source_chars.append(ch)
            word_by_char.append(i)
    source = "".join(source_chars)
    target = _letters(gemini_text)
    if not source or not target:
        raise AlignmentNeedsReview("no comparable spoken characters")

    def candidate(tag: str, a0: int, a1: int, b0: int, b1: int, *,
                  bounded: bool) -> dict[str, Any]:
        indices = sorted({word_by_char[i] for i in range(a0, a1)}) if bounded else []
        times = ({
            "chirp_start_ms": chirp_words[indices[0]]["start_ms"],
            "chirp_end_ms": chirp_words[indices[-1]]["end_ms"],
        } if indices else None)
        left = word_by_char[a0-1] if a0 else None
        right = word_by_char[a0] if a0 < len(word_by_char) else None
        evidence_ids = [
            hashlib.sha256((
                f"{source_sha256 or ''}|{i}|{chirp_words[i]['word']}|"
                f"{chirp_words[i]['start_ms']}|{chirp_words[i]['end_ms']}"
            ).encode()).hexdigest() for i in indices
        ]
        return {
            "kind": {"insert": "GEMINI_UNSUPPORTED_ADDITION",
                     "delete": "GEMINI_POSSIBLE_OMISSION",
                     "replace": "TEXT_DISAGREEMENT"}.get(tag, "UNANCHORED_LONG_SPAN"),
            "comparison_status": "REVIEW_REQUIRED",
            "chirp_char_range": [a0, a1],
            "gemini_char_range": [b0, b1],
            "chirp_normalized_excerpt": source[a0:a1][:500],
            "gemini_normalized_excerpt": target[b0:b1][:500],
            "source_time_start": times["chirp_start_ms"] if times else None,
            "source_time_end": times["chirp_end_ms"] if times else None,
            "source_time_unit": "milliseconds",
            "chirp_evidence_ids": evidence_ids,
            "chirp_timing_evidence": times,
            "adjacent_chirp_context": {
                "left_chirp_word_ms": chirp_words[left]["end_ms"] if left is not None else None,
                "right_chirp_word_ms": chirp_words[right]["start_ms"] if right is not None else None,
            },
            "gemini_timing_evidence": None,
            "auto_replacement_allowed": False,
        }

    candidates: list[dict[str, Any]] = []
    anchors = _anchors(source, target, max_characters)
    matching = compared = 0
    a0 = b0 = 0
    for a1, b1, skip in [*anchors, (len(source), len(target), 0)]:
        part_a, part_b = source[a0:a1], target[b0:b1]
        if part_a == part_b:
            matching += len(part_a)
            compared += len(part_a)
        elif max(len(part_a), len(part_b)) > max_characters:
            candidates.append(candidate("unanchored", a0, a1, b0, b1, bounded=False))
            compared += max(len(part_a), len(part_b))
        else:
            matcher = SequenceMatcher(None, part_a, part_b, autojunk=False)
            compared += max(len(part_a), len(part_b))
            for tag, x0, x1, y0, y1 in matcher.get_opcodes():
                if tag == "equal":
                    matching += x1 - x0
                else:
                    candidates.append(candidate(tag, a0+x0, a0+x1, b0+y0, b0+y1,
                                                bounded=True))
        a0, b0 = a1 + skip, b1 + skip
        matching += skip
        compared += skip
    raw_count = len(candidates)
    candidates = [c for c in candidates if not _is_trivial_candidate(c)]
    filtered_trivial_count = raw_count - len(candidates)
    return {
        "kind": "golden_v2_primary_chirp_comparison",
        "source_sha256": source_sha256,
        "acoustic_coverage": "NOT_DETERMINED_BY_TEXT_DIFF",
        "exact_normalized_match": not candidates and source == target,
        "similarity_ratio_not_accuracy": matching / compared if compared else 0,
        "pending_review_count": len(candidates), "candidates": candidates,
        "filtered_trivial_count": filtered_trivial_count,
        "unaligned_long_spans": sum(c["kind"] == "UNANCHORED_LONG_SPAN" for c in candidates),
        "alignment_method": "unique_monotonic_anchors_with_bounded_local_diff",
        "chirp_timing_authority": True, "auto_publish_authorized": False,
    }
