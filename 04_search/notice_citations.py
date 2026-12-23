"""답변의 인용 구절을 검색 근거와 대조합니다."""
import json
import re

# 검색 근거에 번호 부여
def numbered(evidence):
    return [dict(e, evidence_id=f"P{i}") for i, e in enumerate(evidence, 1)]

# Qwen이 선택한 인용 항목 해석
def parse_selection(text):
    try:
        obj = json.loads(re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text.strip()))
        items = obj.get("items") if isinstance(obj, dict) else []
        return items if isinstance(items, list) else []
    except (TypeError, ValueError, AttributeError):
        return []

# 인용 구절과 원문을 대조해 표시할 답변 구성
def verified_answer(items, evidence, coverage):
    sources = {x["evidence_id"]: x for x in numbered(evidence)}
    visible = {x["pblanc_id"]: x for x in coverage}
    accepted, used, cited = [], set(), []
    for row in (items[:24] if isinstance(items, list) else []):
        if not isinstance(row, dict):
            continue
        ref = row.get("evidence_id")
        src = sources.get(ref) if isinstance(ref, str) else None
        if not src or ref in used or not src.get("document_id"):
            continue
        pid = src.get("pblanc_id")
        if (
            not pid
            or pid != row.get("pblanc_id")
            or visible.get(pid, {}).get("status") != "candidate_chunks_found"
        ):
            continue
        quote = row.get("quote")
        if not isinstance(quote, str) or len(quote.strip()) < 4 or quote.strip() not in src["text"]:
            continue
        accepted.append(dict(pblanc_id=pid, evidence_id=ref, quote=quote.strip()))
        used.add(ref)
        cited.append({k: v for k, v in src.items() if k != "text"})
    lines = []
    for pid, entry in visible.items():
        lines.append(f'{entry.get("display_name") or pid} [{pid}]')
        if entry.get("body_only"):
            lines.append("공고문 공통 근거(개별 주택·임대조건 및 현재 접수 가능 여부 미확정)")
        shown = [c for c in cited if c["pblanc_id"] == pid]
        if not shown:
            lines.append(f'인용 가능한 답변을 확인하지 못했습니다. 검색 상태 {entry["status"]}')
        for c in shown:
            ref = c["evidence_id"]
            lines.append(
                f'[{ref} · {c["file_name"]} · PDF {c["page_number"]}쪽] {sources[ref]["text"]}'
            )
    return {"items": accepted, "citations": cited, "answer": "\n".join(lines) or "근거 확인 필요"}
