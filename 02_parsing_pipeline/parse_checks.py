"""notice_pipeline에서 호출하는 파싱 검증과 수집 통계 함수."""
from __future__ import annotations
from notice_registry import valid_structured_page
from myhome_api import validate_api_rows

# 응답에서 사용량 항목 조회
def _usage_value(obj, *names):
    for name in names:
        value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if value is not None:
            return value
    return None

# 모델별 사용량 기록 형식 통일
def _usage_snapshot(value) -> dict:
    return {
        "input_tokens": _usage_value(
            value, "input_tokens", "total_input_tokens", "prompt_token_count", "promptTokenCount"
        ),
        "cached_input_tokens": _usage_value(
            value,
            "cached_input_tokens",
            "total_cached_tokens",
            "cached_content_token_count",
            "cachedContentTokenCount",
        ),
        "tool_use_tokens": _usage_value(
            value, "tool_use_tokens", "total_tool_use_tokens", "toolUsePromptTokenCount"
        ),
        "output_tokens": _usage_value(
            value,
            "output_tokens",
            "total_output_tokens",
            "candidates_token_count",
            "candidatesTokenCount",
        ),
        "thought_tokens": _usage_value(
            value,
            "thought_tokens",
            "total_thought_tokens",
            "thoughts_token_count",
            "thoughtsTokenCount",
        ),
        "total_tokens": _usage_value(value, "total_tokens", "total_token_count", "totalTokenCount"),
    }

# 페이지 번호와 파싱 결과의 완전성 검사
def _verified_gemini_pages(raw, page_count):
    valid = {}
    if not isinstance(raw, dict):
        return valid
    for key, page in raw.items():
        try:
            number = int(key)
        except (ValueError, TypeError):
            continue
        if 1 <= number <= page_count and valid_structured_page(page, number):
            valid[number] = page
    return valid

# 수집 건수 및 누락 항목 집계
def audit_totals(
    api_rows: list[dict],
    notices: dict,
    mappings: list[dict],
    documents: list[dict],
    expected_api_rows: int | None = None,
) -> dict:
    issues = []
    if expected_api_rows is not None and expected_api_rows != len(api_rows):
        issues.append("api_row_total_mismatch")
    valid_rows = validate_api_rows(api_rows)["valid_rows"]
    if sum(len(n["rows"]) for n in notices.values()) != valid_rows:
        issues.append("notice_grouping_dropped_valid_rows")
    known = {d["document_id"] for d in documents}
    if any(m.get("document_id") not in known for m in mappings):
        issues.append("mapping_to_missing_document")
    linked = {m.get("pblancId") for m in mappings if m.get("document_id") in known}
    if any(pid not in linked for pid in notices):
        issues.append("notice_without_document_mapping")
    composite_counts = {}
    for row in api_rows:
        if not isinstance(row, dict):
            continue
        key = (str(row.get("pblancId", "")).strip(), str(row.get("houseSn", "")).strip())
        if key[0]:
            composite_counts[key] = composite_counts.get(key, 0) + 1
    repeated_composite_excess = sum(n - 1 for n in composite_counts.values() if n > 1)
    zero_counts = {}
    for field in ("houseSn", "rentGtn", "mtRntchrg", "sumSuplyCo", "totHshldCo"):
        zero_counts[field] = sum(
            1
            for row in api_rows
            if isinstance(row, dict) and str(row.get(field, "")).strip() in {"0", "0.0"}
        )
    observed = {
        "api_rows": len(api_rows),
        "notices": len(notices),
        "repeated_pblancId_houseSn_excess_rows": repeated_composite_excess,
        "zero_counts_by_field": zero_counts,
    }
    return {
        "api_rows": len(api_rows),
        "notices": len(notices),
        "documents": len(documents),
        "mappings": len(mappings),
        "observed_data_profile": observed,
        "checks": issues or ["passed"],
        "status": "review_required" if issues else "passed",
    }

