"""Lightweight text-only LLM second-pass triage for post-compare candidates.

Classifies remaining non-trivial ASR disagreements into high-confidence
auto-resolutions (GEMINI / CHIRP) versus items that genuinely require human
audio review (unknown proper names, numeric/dosage conflicts, opposite meanings).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import threading
from typing import Any, Callable

from app.providers.golden_v2_compare import _is_trivial_candidate, _letters

DEFAULT_DOMAIN_GLOSSARY = (
    "美安 / Market America 常見專有名詞：Prime™（不是 Prime 10/team）、"
    "Isotonix、OPC-3、紫錐菊（不是止咳劑）、β葡聚醣、猴頭菇酮、猴頭菇素、"
    "牛初乳、乳鐵蛋白、類澱粉蛋白、海馬迴、免疫球蛋白G (IgG)、萜類、B群、白藜蘆醇、"
    "楊筑雅、李涵穎、大東山樑御珊瑚。"
)

SECOND_PASS_SYSTEM_PROMPT = (
    "你是繁體中文課程逐字稿校對專家。你會收到兩套語音辨識引擎（Chirp 與 Gemini）"
    "在比對後仍存在差異的片段與前後文。請嚴格依規則分類每一題：\n"
    "1. AUTO_GEMINI：上下文與領域詞庫明確顯示 Gemini 正確（例如專有名詞、同音錯字），"
    "或僅為 1-2 字的口語連接詞、代名詞、助動詞、語氣詞增減或口語替換（例如「那/然後」「喔/都」「我/你/會/要」），"
    "只要不改變實質語意，一律以完整聆聽上下文的 Gemini 為準。\n"
    "2. AUTO_CHIRP：上下文明確顯示 Chirp 正確（例如 Gemini 錯別字如「手穫」應為「收穫」）。\n"
    "3. NEEDS_HUMAN：僅限真正影響實質語意或事實者：標題未出現的來賓/夥伴人名、專有名詞/產品名爭議、"
    "數字/劑量/百分比差異、否定詞差異（不/沒/無/非）、或整句語意完全相反。"
)


def _extract_context(norm_gemini_text: str, candidate: dict[str, Any], radius: int = 25) -> str:
    b0, b1 = candidate.get("gemini_char_range") or [0, 0]
    left = norm_gemini_text[max(0, b0 - radius):b0]
    mid = norm_gemini_text[b0:b1]
    right = norm_gemini_text[b1:b1 + radius]
    return f"{left}[{mid}]{right}"


def run_llm_second_pass(
    *,
    comparison: dict[str, Any],
    gemini_text: str,
    source_title: str = "",
    llm_caller: Callable[[str], str] | None = None,
    batch_size: int = 80,
    max_workers: int = 4,
) -> dict[str, Any]:
    """Run lightweight text-only triage over non-trivial comparison candidates."""
    candidates = comparison.get("candidates") or []
    norm_gemini = _letters(gemini_text) if gemini_text else ""

    actionable: list[tuple[int, dict[str, Any]]] = []
    trivial_indices: list[int] = []
    for idx, cand in enumerate(candidates):
        if _is_trivial_candidate(cand):
            trivial_indices.append(idx)
        else:
            actionable.append((idx, cand))

    if llm_caller is None:
        llm_caller = _default_vertex_flash_caller()

    chunks = [actionable[start:start + batch_size] for start in range(0, len(actionable), batch_size)]

    def _eval_chunk(chunk: list[tuple[int, dict[str, Any]]]) -> list[dict[str, Any]]:
        payload = [
            {
                "index": idx,
                "kind": c.get("kind"),
                "chirp": c.get("chirp_normalized_excerpt", ""),
                "gemini": c.get("gemini_normalized_excerpt", ""),
                "context": _extract_context(norm_gemini, c),
            }
            for idx, c in chunk
        ]
        prompt = (
            f"課程檔名：{source_title or '(未提供)'}\n"
            f"領域詞庫：{DEFAULT_DOMAIN_GLOSSARY}\n"
            f"請回傳 JSON 陣列，每筆格式為 "
            '{"index": int, "verdict": "AUTO_GEMINI"|"AUTO_CHIRP"|"NEEDS_HUMAN", "reason": "..."}。\n'
            f"待判讀項目：\n{json.dumps(payload, ensure_ascii=False)}"
        )
        try:
            raw = llm_caller(prompt)
        except Exception:
            raw = "[]"
        parsed = _parse_json_array(raw)
        by_idx = {int(item["index"]): item for item in parsed if isinstance(item, dict) and "index" in item}
        out: list[dict[str, Any]] = []
        for idx, c in chunk:
            item = by_idx.get(idx) or {}
            verdict = item.get("verdict")
            if verdict not in {"AUTO_GEMINI", "AUTO_CHIRP", "NEEDS_HUMAN"}:
                verdict = "NEEDS_HUMAN"
            out.append({
                "candidate_index": idx,
                "verdict": verdict,
                "reason": str(item.get("reason") or "fallback to human review").strip(),
                "chirp": c.get("chirp_normalized_excerpt", ""),
                "gemini": c.get("gemini_normalized_excerpt", ""),
                "source_time_start": c.get("source_time_start"),
                "source_time_end": c.get("source_time_end"),
            })
        return out

    decisions: list[dict[str, Any]] = []
    if len(chunks) <= 1 or max_workers <= 1:
        for chunk in chunks:
            decisions.extend(_eval_chunk(chunk))
    else:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(chunks))) as pool:
            for res in pool.map(_eval_chunk, chunks):
                decisions.extend(res)

    auto_resolved = [d for d in decisions if d["verdict"] != "NEEDS_HUMAN"]
    needs_human = [d for d in decisions if d["verdict"] == "NEEDS_HUMAN"]
    return {
        "schema": "golden-v2-llm-second-pass-v1",
        "source_title": source_title,
        "total_candidates": len(candidates),
        "filtered_trivial_count": len(trivial_indices),
        "evaluated_count": len(actionable),
        "auto_resolved_count": len(auto_resolved),
        "needs_human_count": len(needs_human),
        "decisions": decisions,
        "needs_human": needs_human,
    }


def _parse_json_array(raw: str) -> list[dict[str, Any]]:
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines[-1].startswith("```") else lines[1:]).strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _default_vertex_flash_caller() -> Callable[[str], str]:
    from google.genai import types
    from app.pipeline.golden_v2_runtime_services import _clients

    tls = threading.local()

    def _get_client():
        client = getattr(tls, "vertex", None)
        if client is None:
            client, _, _ = _clients()
            tls.vertex = client
        return client

    def _call(prompt: str) -> str:
        resp = _get_client().models.generate_content(
            model="gemini-4-hydrogen",
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SECOND_PASS_SYSTEM_PROMPT,
                temperature=0.0,
                response_mime_type="application/json",
                thinking_config=types.ThinkingConfig(
                    thinking_level=types.ThinkingLevel.LOW,
                ),
                http_options=types.HttpOptions(timeout=60000),
            ),
        )
        return resp.text or "[]"

    return _call
