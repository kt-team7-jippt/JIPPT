"""정정 전후 변경된 사실과 공고별 적용 범위를 확인합니다."""
from __future__ import annotations
import json, re
from notice_registry import NoticeRegistry
from notice_versions import canonical_url as _canonical_page_url

# 정정 전후에 비교할 항목 식별
def _revision_fact_identity(item: dict) -> tuple[str, str]:
    fact = item.get("fact") or {}
    compact = lambda value: re.sub(r"\s+", " ", str(value or "")).strip().casefold()
    scope = {
        "option_label": compact(item.get("option_label")),
        "option_applicability": compact(item.get("option_applicability")),
        "subject": compact(item.get("subject") or fact.get("subject")),
        "condition": compact(item.get("condition_text") or fact.get("condition")),
    }
    field = str(item.get("field_name") or fact.get("field_name") or "unknown").strip()
    return json.dumps(scope, ensure_ascii=False, sort_keys=True), field

# 정정 비교에 필요한 값 추출
def _revision_fact_value(item: dict) -> dict:
    fact = item.get("fact") or {}
    return {
        "raw_value": item.get("raw_value", fact.get("value")),
        "normalized_number": item.get("normalized_number"),
        "unit": item.get("unit_text", fact.get("unit")),
        "condition": item.get("condition_text", fact.get("condition")),
        "page": item.get("source_page"),
        "option_label": item.get("option_label"),
        "applicability": item.get("option_applicability"),
        "subject": item.get("subject", fact.get("subject")),
        "confidence_status": item.get("confidence_status", fact.get("confidence_status")),
    }

# 정정 전후 값의 일치 여부 확인
def _revision_values_equal(left: list[dict], right: list[dict]) -> bool:

    # 비교용 정렬 키 생성
    def key(value):
        number = value.get("normalized_number")
        unit = re.sub(r"\s+", "", str(value.get("unit") or "")).casefold()
        if number is not None:
            try:
                number = float(number)
            except (TypeError, ValueError):
                pass
        raw = re.sub(r"\s+", " ", str(value.get("raw_value") or "")).strip().casefold()
        return number, unit, raw
    return sorted(map(key, left), key=str) == sorted(map(key, right), key=str)

# 원공고와 정정본의 필드별 변화 기록
def _compare_revision_facts(
    registry: NoticeRegistry,
    run_id: str,
    pblanc_id: str,
    previous_sha256: str,
    correction_sha256: str,
) -> list[dict]:
    previous = {}
    current = {}
    for item in registry.facts_for_sha(previous_sha256):
        previous.setdefault(_revision_fact_identity(item), []).append(_revision_fact_value(item))
    for item in registry.facts_for_sha(correction_sha256):
        current.setdefault(_revision_fact_identity(item), []).append(_revision_fact_value(item))
    results = []
    all_keys = sorted(set(previous) | set(current))
    for scope_key, field_name in all_keys:
        before = previous.get((scope_key, field_name), [])
        after = current.get((scope_key, field_name), [])
        if before and after:
            status = "unchanged" if _revision_values_equal(before, after) else "changed_candidate"
        elif after:
            status = "new_in_correction"
        else:
            # 추출 누락만으로 정정본에서 해당 값이 삭제됐다고 판단하지 않습니다.
            status = "not_found_in_correction_parse"
        comparison_id = registry.save_revision_fact_comparison(
            run_id,
            pblanc_id,
            previous_sha256,
            correction_sha256,
            scope_key,
            field_name,
            before,
            after,
            status,
            {
                "rule": "same explicit option/scope + field; no page-position or houseSn inference",
                "absence_is_not_proof_of_deletion": True,
            },
        )
        results.append(
            {
                "comparison_id": comparison_id,
                "pblancId": pblanc_id,
                "previous_sha256": previous_sha256,
                "correction_sha256": correction_sha256,
                "scope": json.loads(scope_key),
                "field_name": field_name,
                "previous_values": before,
                "correction_values": after,
                "status": status,
            }
        )
    return results

# 연속된 정정 페이지의 선후 관계 확인
def _resolve_correction_chains(relations: list[dict], visited: dict[str, dict]) -> dict[str, dict]:
    edges_by_pid: dict[str, set[tuple[str, str]]] = {}
    for relation in relations:
        source = _canonical_page_url(relation.get("source_url") or "")
        target = _canonical_page_url(relation.get("correction_url") or "")
        if not source or not target or source == target:
            continue
        for pid in relation.get("pblanc_ids", []) or []:
            pid = str(pid or "").strip()
            if pid:
                edges_by_pid.setdefault(pid, set()).add((source, target))
    visited_by_url = {
        _canonical_page_url(key): value
        for key, value in visited.items()
        if _canonical_page_url(key)
    }
    decisions = {}
    for pid, edges in edges_by_pid.items():
        graph: dict[str, set[str]] = {}
        sources = set()
        targets = set()
        for source, target in edges:
            graph.setdefault(source, set()).add(target)
            sources.add(source)
            targets.add(target)
        roots = sorted(sources - targets)
        reasons = []
        latest = set()
        reachable_all = set()
        if not roots:
            reasons.append("correction_link_graph_has_no_root")
        for root in roots:
            entry = visited_by_url.get(root)
            if entry is None:
                reasons.append(f"correction_source_page_not_inspected:{root}")
            elif entry.get("error"):
                reasons.append(f"correction_source_page_inspection_failed:{root}")
            elif (entry.get("result") or {}).get("correction_check_status") == "unconfirmed":
                reasons.append(f"correction_source_check_unconfirmed:{root}")
            reachable = set()
            pending = [root]
            while pending:
                node = pending.pop()
                if node in reachable:
                    continue
                reachable.add(node)
                pending.extend(graph.get(node, set()) - reachable)
            reachable_all.update(reachable)
            leaves = {node for node in reachable & targets if not graph.get(node)}
            if len(leaves) == 1:
                latest.update(leaves)
            elif not leaves:
                reasons.append(f"correction_chain_has_no_terminal_page:{root}")
            else:
                reasons.append(f"multiple_terminal_corrections:{root}:{','.join(sorted(leaves))}")
        for target in sorted(targets):
            entry = visited_by_url.get(target)
            if entry is None:
                reasons.append(f"correction_target_not_inspected:{target}")
                continue
            if entry.get("error"):
                reasons.append(f"correction_page_inspection_failed:{target}")
            result = entry.get("result") or {}
            if result.get("correction_check_status") == "unconfirmed":
                reasons.append(f"nested_correction_check_unconfirmed:{target}")
        status = "needs_review" if reasons else "latest_identified"
        decisions[pid] = {
            "pblancId": pid,
            "status": status,
            "root_urls": roots,
            "correction_page_urls": sorted(targets),
            "latest_page_urls": sorted(latest) if not reasons else [],
            "superseded_correction_page_urls": sorted(targets - latest),
            "reasons": list(dict.fromkeys(reasons)),
        }
    return decisions

# 문서와 연결할 공고 범위 판별
def _mapping_targets(
    candidate: dict, origin_pblanc_ids: list[str], page_text: str
) -> tuple[list[str], str]:
    origins = list(dict.fromkeys(str(x) for x in origin_pblanc_ids if x))
    if len(origins) == 1:
        return origins, "confirmed_single_notice_source_url"
    ids = [str(x) for x in candidate.get("applicable_pblanc_ids", []) or []]
    quote = str(candidate.get("mapping_evidence") or "").strip()
    compact = lambda s: re.sub(r"\s+", " ", str(s or "")).strip().casefold()
    if (
        ids
        and quote
        and all(x in origins for x in ids)
        and all(x in quote for x in ids)
        and compact(quote) in compact(page_text)
    ):
        return list(dict.fromkeys(ids)), "confirmed_exact_page_quote"
    return [], "shared_url_mapping_unconfirmed"
