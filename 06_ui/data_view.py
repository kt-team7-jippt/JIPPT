"""데이터 관리 탭의 조회·대조표. 이미 저장된 실행을 표시합니다."""
import csv
import io
import json
import streamlit as st
from notice_review import review_controls

# 경과 시간을 분과 초로 표시
def _format_elapsed(seconds: float | int | None) -> str:
    try:
        value = max(0, int(float(seconds or 0)))
    except (TypeError, ValueError):
        value = 0
    minutes, remainder = divmod(value, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:d}:{minutes:02d}:{remainder:02d}" if hours else f"{minutes:02d}:{remainder:02d}"


def show_audit(registry, selected_run_id, selected_run_summary, busy):
    st.caption(f"선택한 실행 · {selected_run_id[:8]}")
    if not busy:
        review_controls(st, registry, selected_run_id)
    if selected_run_summary.get("elapsed_seconds") is not None:
        stage_name_ko = {
            "api": "마이홈 API 조회",
            "register": "원본 저장",
            "urls": "URL 정리",
            "pages": "웹페이지 조사",
            "downloads": "첨부 다운로드·검증",
            "parsing": "PDF 파싱",
            "metadata": "API·PDF 대조와 SQLite 정리",
            "indexing": "임베딩·Chroma 색인",
            "complete": "완료 처리",
        }
        stage_times = selected_run_summary.get("stage_durations_seconds") or {}
        with st.expander(
            f"이 실행의 소요 시간 · {_format_elapsed(selected_run_summary['elapsed_seconds'])}",
            expanded=False,
        ):
            st.write(
                {
                    stage_name_ko.get(name, name): _format_elapsed(seconds)
                    for name, seconds in stage_times.items()
                }
            )
            st.caption(
                "총 시간에는 API·Gemini·브라우저·네트워크 대기가 들어갑니다. Gemini 응답에 걸린 시간만 따로 계산한 값은 아닙니다."
            )
    selected_audit_report = registry.audit(selected_run_id)
    input_policy = selected_audit_report.get("gemini_input_policy") or {}
    with st.expander("반복 실행에서 예전 자료와 이번 자료가 만나는 방식", expanded=False):
        st.caption(
            "예전 API 행과 PDF 파싱값은 Gemini 요청에 보내지 않습니다. Gemini는 이번 실행에서 관찰·검증한 API 행, URL 페이지 근거, 현재 PDF 페이지 구조만 보고 검색용 행을 제안합니다. 예전 자료와의 변경 비교는 토큰을 쓰는 Gemini 판단에 섞지 않고 SQLite가 실행별 원본·SHA·정정 관계를 기준으로 기록합니다."
        )
        if input_policy:
            st.write(
                {
                    "이번 Gemini 요청에 포함한 이전 실행 API 행": input_policy.get(
                        "previous_run_api_rows_included", 0
                    ),
                    "이번 Gemini 요청에 포함한 이전 실행 PDF": input_policy.get(
                        "previous_run_pdf_documents_included", 0
                    ),
                    "현재 실행 자료만 사용": input_policy.get("uses_only_current_run_inputs", False),
                    "처리 방식": input_policy.get("reason"),
                }
            )
        st.caption(
            "아래 전국 스냅샷 대조표는 API 원본의 실행 간 차이를, SQLite 정리 결과 비교는 검색용 파생 행의 차이를 보여 줍니다. 각 실행의 ‘원본 API ↔ PDF에서 정리한 값 대조’ 표와 JSON/CSV 내려받기로 행별 출처도 확인할 수 있습니다."
        )
    selected_chroma_backend = str(selected_run_summary.get("chroma_location") or "")
    selected_chroma_status = str(selected_run_summary.get("chroma_status") or "")
    if selected_chroma_backend == "windows_local":
        st.warning("이전 PC 색인 기록입니다. Drive에서 문서를 검색하려면 PDF 연결을 확인하고 복구 시 Chroma 색인을 갱신하세요.")
    st.caption("Drive 색인 상태 · " + (selected_chroma_status or "이전 실행 기록"))
    snapshot_record = registry.api_snapshot_delta_for_run(selected_run_id)
    if snapshot_record:
        snapshot_comparison = snapshot_record.get("comparison") or {}
        if not snapshot_record.get("snapshot_complete"):
            st.warning(
                "이 실행은 전국 API 전체 응답으로 검증되지 않았습니다. 받은 행은 검토할 수 있지만, 빠진 공고가 없다고 단정하지 않으며 전국 전체 비교·최신화 완료로 보지 않습니다."
            )
        with st.expander("이번 전국 수집과 기존 SQLite 스냅샷 비교", expanded=False):
            if not snapshot_record.get("previous_run_id"):
                st.info(
                    "비교할 이전의 완전한 동일 범위 스냅샷이 없습니다. 이번 수집은 기준 스냅샷으로 저장됩니다."
                )
            st.write(
                {
                    "이전 완전 수집 run_id": snapshot_record.get("previous_run_id"),
                    "전국 응답 완전성": bool(snapshot_record.get("snapshot_complete")),
                    "기존 원본 행 수": snapshot_comparison.get("previous_raw_row_count"),
                    "이번 원본 행 수": snapshot_comparison.get("current_raw_row_count"),
                    "동일 원본 행 반복 수": snapshot_comparison.get("exact_row_occurrences_unchanged"),
                    "새 원본 행 버전 수": snapshot_comparison.get("new_row_version_occurrences"),
                    "완전 응답에서 미수록으로 보이는 행 수": snapshot_comparison.get(
                        "not_seen_old_row_occurrences"
                    ),
                    "새 pblancId": snapshot_comparison.get("new_pblanc_ids"),
                    "완전 응답에서 보이지 않은 pblancId": snapshot_comparison.get(
                        "pblanc_ids_absent_from_complete_snapshot"
                    ),
                }
            )
            local_history = snapshot_comparison.get("prior_local_history") or {}
            st.write(
                {
                    "기존 SQLite 전체 이력 실행 수": local_history.get("historical_run_count"),
                    "기존 SQLite 전체 이력 API 행 수": local_history.get("historical_raw_row_count"),
                    "이번 행 중 과거에 같은 원본이 있던 수": local_history.get(
                        "current_raw_rows_seen_exactly_in_local_history"
                    ),
                    "기존 SQLite 이력에 없던 원본 행 수": local_history.get(
                        "current_raw_row_occurrences_new_to_local_history"
                    ),
                    "과거에는 있었지만 현재 전국 응답에는 없는 공고 ID": local_history.get(
                        "historically_observed_pblanc_ids_not_in_current_snapshot"
                    ),
                    "과거 이력과 값이 달라 보이는 후보": len(
                        local_history.get("historical_composite_change_candidates") or []
                    ),
                }
            )
            changes = snapshot_comparison.get("composite_key_change_candidates") or []
            if changes:
                st.markdown("**같은 pblancId·houseSn 묶음의 변경 후보**")
                st.dataframe(
                    [
                        {
                            "pblancId": item["pblanc_id"],
                            "houseSn 진단값": item["houseSn_diagnostic_value"],
                            "연결 상태": item["pairing_status"],
                            "필드 변경 후보": json.dumps(item["field_differences"], ensure_ascii=False),
                            "이전 API 행": json.dumps(item["previous_rows"], ensure_ascii=False),
                            "현재 API 행": json.dumps(item["current_rows"], ensure_ascii=False),
                        }
                        for item in changes
                    ],
                    width="stretch",
                    hide_index=True,
                )
            history_changes = local_history.get("historical_composite_change_candidates") or []
            if history_changes:
                st.markdown("**기존 SQLite 이력과 달라 보이는 API 행 후보**")
                st.dataframe(
                    [
                        {
                            "pblancId": item["pblanc_id"],
                            "houseSn 진단값": item["houseSn_diagnostic_value"],
                            "이전 실행": item["previous_run_id"],
                            "이전 조회 범위": json.dumps(item["previous_scope"], ensure_ascii=False),
                            "연결 상태": item["pairing_status"],
                            "필드 변경 후보": json.dumps(item["field_differences"], ensure_ascii=False),
                        }
                        for item in history_changes
                    ],
                    width="stretch",
                    hide_index=True,
                )
            st.caption(
                "이 비교는 변경 후보를 보여 주는 감사자료입니다. pblancId·houseSn 값이 같다고 같은 행이라고 확정하거나 원본을 합치지 않습니다. 원본 행은 실행별로 그대로 남습니다."
            )
            st.download_button(
                "이 실행 API 스냅샷 비교 JSON 다운로드",
                json.dumps(snapshot_comparison, ensure_ascii=False, indent=2),
                file_name=f"api_snapshot_delta_{selected_run_id}.json",
                mime="application/json",
                key=f"snapshot_delta_download_{selected_run_id}",
            )
            previous_snapshot_run_id = str(snapshot_record.get("previous_run_id") or "")
            if previous_snapshot_run_id:
                derived_delta = registry.compare_canonical_offer_runs(
                    previous_snapshot_run_id, selected_run_id
                )
                with st.expander("SQLite 정리 결과: 직전 전국본과 이번 실행 비교", expanded=False):
                    if not snapshot_record.get("snapshot_complete"):
                        st.warning(
                            "이번 API 조회가 완전한 전국 응답으로 확인되지 않았습니다. 아래 파생 행 차이는 참고용이며, 최신 전국본 교체로 해석하면 안 됩니다."
                        )
                    st.write(
                        {
                            "이전 파생 행 수": derived_delta["previous_offer_count"],
                            "이번 파생 행 수": derived_delta["current_offer_count"],
                            "완전히 같은 정리 행 수": derived_delta["unchanged_exact_rows"],
                            "이전 실행에만 있는 후보": len(derived_delta["previous_only_candidates"]),
                            "이번 실행에만 있는 후보": len(derived_delta["current_only_candidates"]),
                        }
                    )
                    if derived_delta["previous_offer_count"] == 0 and registry.rows_for_run(
                        previous_snapshot_run_id
                    ):
                        st.warning(
                            "이전 실행에는 API 원본은 있지만 현재 방식의 정리 행(canonical_offer)이 저장되지 않은 구버전일 수 있습니다. 따라서 ‘이번 실행에만 있음’은 실제 신규 공고가 아니라 이전 버전에서 정리 행을 만들지 않았던 결과일 수 있습니다."
                        )
                    st.caption(
                        derived_delta["matching_rule"]
                        + " ‘이전 실행에만 있음’은 삭제 명령이 아니며, ‘이번 실행에만 있음’은 신규·변경 후보입니다. 원본 API 행과 이전 SQLite 자료는 보존됩니다."
                    )
                    for label, key in (
                        ("이전 실행에만 있는 정리 행", "previous_only_candidates"),
                        ("이번 실행에만 있는 정리 행", "current_only_candidates"),
                    ):
                        candidates = derived_delta[key]
                        if candidates:
                            st.markdown(f"**{label}**")
                            st.dataframe(
                                [
                                    {
                                        "공고 ID": ", ".join(item.get("pblanc_ids") or []),
                                        "공고명": item.get("display_name"),
                                        "작업": item.get("operation"),
                                        "선택지": item.get("option_label"),
                                        "상태": item.get("status"),
                                        "검색 가능": item.get("search_eligible"),
                                        "필터값": json.dumps(
                                            item.get("fields") or [], ensure_ascii=False
                                        ),
                                        "원본 행 내용 해시": ", ".join(
                                            item.get("source_api_row_hashes") or []
                                        ),
                                        "PDF SHA": ", ".join(item.get("document_sha256s") or []),
                                    }
                                    for item in candidates[:500]
                                ],
                                width="stretch",
                                hide_index=True,
                            )
                    st.download_button(
                        "전국 이전본 ↔ 이번본 SQLite 정리 행 비교 JSON 다운로드",
                        json.dumps(derived_delta, ensure_ascii=False, indent=2),
                        file_name=f"canonical_offer_delta_{selected_run_id[:12]}.json",
                        mime="application/json",
                        key=f"canonical_delta_download_{selected_run_id}",
                    )
            else:
                st.caption("같은 범위의 이전 완전 전국본이 없어 실행 간 파생 행 비교는 아직 없습니다.")
    gemini_usage = registry.gemini_usage_for_run(selected_run_id)
    if gemini_usage:
        with st.expander("이번 실행의 Gemini 토큰·예상 비용", expanded=False):
            with_usage = [
                x
                for x in gemini_usage
                if x.get("input_tokens") is not None or x.get("output_tokens") is not None
            ]
            priced = [x for x in gemini_usage if x.get("estimated_cost_usd") is not None]
            u1, u2, u3, u4 = st.columns(4)
            u1.metric("Gemini API 호출", len(gemini_usage))
            u2.metric("입력 토큰", f"{sum(int(x.get('input_tokens') or 0) for x in with_usage):,}")
            u3.metric(
                "출력 토큰",
                f"{sum(int(x.get('output_tokens') or 0)+int(x.get('thought_tokens') or 0) for x in with_usage):,}",
            )
            estimated = sum(float(x["estimated_cost_usd"]) for x in priced) if priced else None
            u4.metric(
                "예상 비용 (USD)",
                f"${estimated:.6f}" if estimated is not None else "단가/사용량 미확인",
            )
            st.dataframe(
                [
                    {
                        "기능": x["operation"],
                        "모델": x["model"],
                        "입력 토큰": x["input_tokens"],
                        "캐시 토큰": x["cached_input_tokens"],
                        "도구 토큰": x["tool_use_tokens"],
                        "출력 토큰": x["output_tokens"],
                        "생각 토큰": x["thought_tokens"],
                        "전체 토큰": x["total_tokens"],
                        "예상 비용 (USD)": (
                            None
                            if x["estimated_cost_usd"] is None
                            else round(x["estimated_cost_usd"], 8)
                        ),
                    }
                    for x in gemini_usage
                ],
                width="stretch",
                hide_index=True,
            )
            st.caption(
                f"토큰 사용량 확인 {len(with_usage)}/{len(gemini_usage)}회 · 단가까지 적용해 비용을 계산한 호출 {len(priced)}/{len(gemini_usage)}회"
            )
            st.caption(
                "Google 응답 usage와 설정 단가로 계산한 표준 유료 요금 추정치입니다. 실패한 HTTP 요청은 응답 usage가 없어 별도 금액으로 계산할 수 없고, 무료 할당량, 할인/계약, 세금, 콘솔 반영 지연 및 별도 요금도 반영하지 않습니다. 실제 청구액은 Google AI Studio 사용량 화면에서 확인하세요."
            )
    revision_rows = registry.revision_comparisons_for_run(selected_run_id)
    reconciliation_rows = registry.reconciliations_for_run(selected_run_id)
    api_pdf_matches = registry.api_pdf_option_matches_for_run(selected_run_id)
    if revision_rows or reconciliation_rows or api_pdf_matches:
        with st.expander("정정 PDF와 기존 자료 대조", expanded=False):
            if revision_rows:
                status_labels = {
                    "unchanged": "같음",
                    "changed_candidate": "변경 후보",
                    "new_in_correction": "정정본에 새로 추출",
                    "not_found_in_correction_parse": "정정본에서 미발견(삭제 확정 아님)",
                    "pairing_unconfirmed": "이전본·정정본 짝 미확인",
                }
                st.caption(
                    "정정 PDF는 전체 공고의 현재본으로 검색합니다. 아래 표는 이전 PDF와 정정 PDF에서 추출한 값의 차이를 페이지·선택지 단위로 비교합니다."
                )
                st.dataframe(
                    [
                        {
                            "공고 ID": item["pblanc_id"],
                            "항목": item["field_name"],
                            "범위": json.dumps(item["scope"], ensure_ascii=False),
                            "이전 PDF 값": json.dumps(item["previous_values"], ensure_ascii=False),
                            "정정 PDF 값": json.dumps(item["correction_values"], ensure_ascii=False),
                            "비교 결과": status_labels.get(
                                item["comparison_status"], item["comparison_status"]
                            ),
                            "이전 SHA": item["previous_sha256"],
                            "정정 SHA": item["correction_sha256"],
                        }
                        for item in revision_rows
                    ],
                    width="stretch",
                    hide_index=True,
                )
                st.caption(
                    "‘정정본에서 미발견’은 파싱 누락일 수 있어 삭제로 확정하지 않습니다. API 원본값도 자동 덮어쓰지 않고 별도 보존합니다."
                )
            if reconciliation_rows:
                st.markdown("**API 행과 공고문 PDF 값 대조**")
                reconciliation_labels = {
                    "match": "일치",
                    "mismatch": "불일치(검토 필요)",
                    "unconfirmed": "미확인",
                }
                st.dataframe(
                    [
                        {
                            "공고 ID": item["pblanc_id"],
                            "항목": item["field_name"],
                            "API 값": json.dumps(item["api_value"], ensure_ascii=False),
                            "PDF 값": json.dumps(item["pdf_value"], ensure_ascii=False),
                            "상태": reconciliation_labels.get(item["status"], item["status"]),
                            "근거": json.dumps(item["evidence"], ensure_ascii=False),
                        }
                        for item in reconciliation_rows
                    ],
                    width="stretch",
                    hide_index=True,
                )
                st.caption(
                    "명확한 공고 공통 텍스트·날짜만 자동 대조합니다. 금액 단위가 불명확하거나 선택지와 API 행을 연결할 근거가 없으면 ‘미확인’으로 둡니다. ‘불일치’도 원문 페이지와 함께 검토 후보로 보이며 API 값을 자동 덮어쓰지 않습니다."
                )
            if api_pdf_matches:
                st.markdown("**API 행과 PDF 주택 선택지 연결 검사**")
                match_labels = {
                    "confirmed": "직접 근거로 연결",
                    "candidate": "후보 (행 연결 미확정)",
                    "unmatched": "연결하지 않음",
                }
                st.dataframe(
                    [
                        {
                            "공고 ID": item["pblanc_id"],
                            "API 행 ID": item["row_id"],
                            "PDF SHA": item["sha256"],
                            "선택지 ID": item["option_id"],
                            "상태": match_labels.get(item["status"], item["status"]),
                            "근거 문구": item.get("evidence", {}).get("evidence_quote"),
                            "연결 근거 필드": ", ".join(
                                item.get("evidence", {}).get("matched_api_fields", [])
                            ),
                            "검증": json.dumps(
                                item.get("evidence", {}).get("validation", {}), ensure_ascii=False
                            ),
                        }
                        for item in api_pdf_matches
                    ],
                    width="stretch",
                    hide_index=True,
                )
                st.caption(
                    "이 표는 기존 직접 매핑 진단 기록입니다. 현재 기본 조건 필터는 이 후보 표가 아니라 API/PDF 전체 대조 후 검증된 canonical_offer만 사용합니다."
                )


def show_comparison(registry, selected_run_id, saved_api_rows, saved_offers):
    with st.expander("원본 API ↔ PDF에서 정리한 값 대조·오류 확인", expanded=False):
        st.markdown("""
        위쪽 검색 화면은 `ready_for_filter` 상태의 파생 행만 사용합니다. 이 표에는 검색 확정 행과 검토 대기 행을 모두 표시해,
        어떤 API 원본 행이 어떤 PDF 페이지·선택지·사실과 연결됐는지, 쪼개기/합치기/미확인이 어떻게 저장됐는지 확인할 수 있습니다.
        모든 원본 행은 별도로 보존하며, 자동 연결이 애매하면 누락이 아니라 `미확인/검토 대기`로 남습니다.
        """)
        row_lookup = {str(x["row_id"]): x for x in saved_api_rows}
        used_row_ids = set()
        review_rows = []
        for offer in saved_offers:
            source_rows = {str(x.get("row_id")) for x in offer.get("sources", []) if x.get("row_id")}
            source_rows.update(
                str(f.get("source_api_row_id"))
                for f in offer.get("fields", [])
                if f.get("source_api_row_id")
            )
            used_row_ids.update(source_rows)
            api_originals = [
                {
                    "row_id": rid,
                    "row_index": row_lookup[rid].get("row_index"),
                    "pblanc_id": row_lookup[rid].get("pblanc_id"),
                    "raw": row_lookup[rid].get("row"),
                }
                for rid in sorted(source_rows)
                if rid in row_lookup
            ]
            if not offer.get("fields"):
                review_rows.append(
                    {
                        "offer_id": offer["offer_id"],
                        "scope_id": offer.get("scope_id"),
                        "operation": offer.get("operation"),
                        "status": offer.get("status"),
                        "search_eligible": offer.get("search_eligible"),
                        "pblanc_ids": offer.get("pblanc_ids"),
                        "display_name": offer.get("display_name"),
                        "api_rows": api_originals,
                        "field": None,
                        "documents": offer.get("documents"),
                        "validation": offer.get("validation"),
                        "proposal": offer.get("proposal"),
                    }
                )
            for field in offer.get("fields", []):
                review_rows.append(
                    {
                        "offer_id": offer["offer_id"],
                        "scope_id": offer.get("scope_id"),
                        "operation": offer.get("operation"),
                        "status": offer.get("status"),
                        "search_eligible": offer.get("search_eligible"),
                        "pblanc_ids": offer.get("pblanc_ids"),
                        "display_name": offer.get("display_name"),
                        "api_rows": api_originals,
                        "field": {
                            **(field.get("field") or {}),
                            "filter_key": field.get("filter_key"),
                            "validation_status": field.get("validation_status"),
                            "source_type": field.get("source_type"),
                            "raw_value": field.get("raw_value"),
                            "unit_text": field.get("unit_text"),
                            "page_number": field.get("page_number"),
                            "sha256": field.get("sha256"),
                        },
                        "documents": offer.get("documents"),
                        "validation": offer.get("validation"),
                        "proposal": offer.get("proposal"),
                    }
                )
        uncovered_rows = [x for x in saved_api_rows if str(x["row_id"]) not in used_row_ids]
        counts = {}
        for item in saved_offers:
            counts[item.get("status", "unknown")] = counts.get(item.get("status", "unknown"), 0) + 1
        st.caption(
            f"API 원본 {len(saved_api_rows):,}행 · 정리 제안 {len(saved_offers):,}개 · 상태별 {json.dumps(counts,ensure_ascii=False)} · 파생 행에 아직 연결되지 않은 API 원본 {len(uncovered_rows):,}행"
        )
        if uncovered_rows:
            st.warning(
                "아래 원본 행은 파생 행에 연결되지 않았습니다. 자동으로 숨기지 않고 별도 목록으로 표시합니다."
            )
            st.dataframe(
                [
                    {
                        "row_id": x["row_id"],
                        "원본 행 번호": x.get("row_index"),
                        "공고 ID": x.get("pblanc_id"),
                        "원본 JSON": json.dumps(x.get("row"), ensure_ascii=False),
                    }
                    for x in uncovered_rows
                ],
                width="stretch",
                hide_index=True,
            )
        if review_rows:
            display_rows = []
            for item in review_rows:
                field = item.get("field") or {}
                sources = field.get("source_ref_ids") or []
                display_rows.append(
                    {
                        "공고 ID": ", ".join(item.get("pblanc_ids") or []),
                        "공고명": item.get("display_name"),
                        "파생 offer_id": item.get("offer_id"),
                        "정리 방식": item.get("operation"),
                        "검증 상태": item.get("status"),
                        "기본 필터 표시": item.get("search_eligible"),
                        "항목": field.get("field_name"),
                        "필터 키": field.get("filter_key"),
                        "API 원본 행 전체": json.dumps(
                            item.get("api_rows") or [], ensure_ascii=False, default=str
                        ),
                        "출처 종류": field.get("source_type"),
                        "원문 값": field.get("raw_value"),
                        "단위": field.get("unit_text"),
                        "조건/적용 범위": field.get("condition_text")
                        or field.get("applicability_scope"),
                        "PDF 근거 문구": field.get("evidence_quote"),
                        "대조 상태": field.get("comparison_status"),
                        "근거 ID": ", ".join(map(str, sources)),
                        "PDF 쪽": field.get("page_number"),
                        "PDF SHA256": field.get("sha256"),
                        "선택지 ID": field.get("option_id"),
                        "현재 연결 PDF": json.dumps(item.get("documents") or [], ensure_ascii=False),
                        "검증 세부": json.dumps(item.get("validation") or {}, ensure_ascii=False),
                    }
                )
            st.dataframe(display_rows[:1200], width="stretch", hide_index=True)
            review_payload = json.dumps(
                {
                    "run_id": selected_run_id,
                    "raw_api_rows": saved_api_rows,
                    "canonical_offers": saved_offers,
                    "uncovered_api_rows": uncovered_rows,
                    "field_rows": review_rows,
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ).encode("utf-8")
            st.download_button(
                "원본 API ↔ 파생 행 전체 대조 JSON 내려받기",
                review_payload,
                file_name=f"api_canonical_review_{selected_run_id[:12]}.json",
                mime="application/json",
                key="download_canonical_review_json",
            )
            csv_buffer = io.StringIO()
            csv_fields = list(display_rows[0].keys()) if display_rows else []
            writer = csv.DictWriter(csv_buffer, fieldnames=csv_fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(display_rows)
            st.download_button(
                "파생 행·필드 비교표 CSV 내려받기",
                csv_buffer.getvalue().encode("utf-8-sig"),
                file_name=f"api_canonical_review_{selected_run_id[:12]}.csv",
                mime="text/csv",
                key="download_canonical_review_csv",
                disabled=not bool(display_rows),
            )
        else:
            st.info(
                "이 실행에는 비교할 PDF 추출 메타데이터가 없습니다. PDF 다운로드·검증·파싱 상태를 아래 오류 목록에서 확인하세요."
            )
        duplicate_rows = [
            x
            for x in saved_api_rows
            if x.get("exact_duplicate_count", 1) > 1
            or x.get("composite_duplicate_count", 1) > 1
            or x.get("composite_variant_count", 1) > 1
        ]
        st.markdown(f"#### 반복·값 변형이 있는 API 원본 행 ({len(duplicate_rows):,}행)")
        st.caption(
            "중복 진단은 원본 행을 제거하지 않습니다. houseSn은 PDF 페이지나 단지에 연결하는 키가 아닙니다."
        )
        if duplicate_rows:
            st.dataframe(
                [
                    {
                        "원본 행 번호": x.get("row_index"),
                        "공고 ID": x.get("pblanc_id"),
                        "houseSn": x.get("house_sn"),
                        "동일 JSON 반복 수": x.get("exact_duplicate_count"),
                        "같은 pblancId+houseSn 행 수": x.get("composite_duplicate_count"),
                        "같은 복합키의 서로 다른 값 조합 수": x.get("composite_variant_count"),
                        "전체 원본 JSON": json.dumps(x.get("row", {}), ensure_ascii=False),
                    }
                    for x in duplicate_rows[:1200]
                ],
                width="stretch",
                hide_index=True,
            )
            if len(duplicate_rows) > 1200:
                st.caption(
                    "화면에는 처음 1,200행만 표시합니다. 원본 API 행은 SQLite와 api_rows.jsonl에 모두 보존됩니다."
                )
        else:
            st.caption("이 실행에서는 반복 또는 값 변형으로 표시된 API 행이 없습니다.")
        page_inspections = registry.inspections_for_run(selected_run_id)
        st.markdown(f"#### 페이지별 조사 결과 ({len(page_inspections):,}개 URL/페이지)")
        if page_inspections:
            page_rows = []
            for item in page_inspections:
                info = item.get("report") or {}
                summary = info.get("summary") or {}
                page_rows.append(
                    {
                        "조사 페이지 URL": item.get("url"),
                        "제목": item.get("page_title"),
                        "상태": item.get("status"),
                        "첨부 후보 수": summary.get(
                            "attachment_candidates", summary.get("pdf_candidates")
                        ),
                        "정정 링크 후보 수": summary.get("correction_link_candidates"),
                        "Gemini가 고른 PDF 수": summary.get("gemini_notice_pdf_selections"),
                        "페이지 불확실성/오류": item.get("error") or info.get("uncertainty"),
                        "조사 요약": json.dumps(summary, ensure_ascii=False),
                    }
                )
            st.dataframe(page_rows, width="stretch", hide_index=True)
        else:
            st.caption("이 실행에는 저장된 페이지 조사 결과가 없습니다.")
        failed_downloads = [
            x
            for x in registry.downloads_for_run(selected_run_id)
            if x.get("status") not in {"valid_pdf", "reused_cached_pdf"}
        ]
        st.markdown(f"#### 다운로드 실패·미확인 ({len(failed_downloads):,}건)")
        if failed_downloads:
            st.dataframe(
                [
                    {
                        "공고 ID": x.get("pblanc_id"),
                        "파일명": x.get("file_name"),
                        "상태": x.get("status"),
                        "오류": x.get("error"),
                        "파일 URL": x.get("file_url"),
                        "발견 페이지": x.get("source_page_url"),
                        "근거": json.dumps(x.get("evidence") or {}, ensure_ascii=False),
                    }
                    for x in failed_downloads
                ],
                width="stretch",
                hide_index=True,
            )
        else:
            st.caption(
                "기록된 다운로드 실패는 없습니다. 첨부 후보가 발견되지 않은 경우는 아래 실행 문제 목록을 확인하세요."
            )
        issue_rows = registry.issues_for_run(selected_run_id)
        st.markdown(f"#### 파싱 누락·매핑·기타 실행 문제 ({len(issue_rows):,}건)")
        if issue_rows:
            st.dataframe(
                [
                    {
                        "심각도": x.get("severity"),
                        "상태": x.get("status"),
                        "대상 종류": x.get("entity_type"),
                        "대상 ID": x.get("entity_id"),
                        "문제 상세": json.dumps(x.get("details") or {}, ensure_ascii=False),
                    }
                    for x in issue_rows
                ],
                width="stretch",
                hide_index=True,
            )
        else:
            st.caption("SQLite에 기록된 실행 문제는 없습니다. 전체 감사 보고서도 함께 확인하세요.")



def show_history(registry, selected_run_id):
    selected_audit_report = registry.audit(selected_run_id)
    st.divider()
    st.subheader("실행 점검·과거 자료")
    if selected_audit_report:
        st.caption("선택한 실행의 Drive 감사 보고서")
        st.download_button(
            "선택한 실행의 감사 보고서 다운로드",
            json.dumps(selected_audit_report,ensure_ascii=False).encode(),
            file_name=f"audit_report_{selected_run_id[:12]}.json",
            mime="application/json",
            key=f"selected_audit_download_{selected_run_id}",
        )
    else:
        st.caption(
            "선택한 과거 실행의 별도 감사 JSON은 없습니다. SQLite 안의 원본 행·대조·오류 기록은 그대로 조회할 수 있습니다."
        )
    with st.expander("저장된 공고 수명주기 보기"):
        st.dataframe(
            [
                {
                    **{
                        k: item.get(k)
                        for k in (
                            "pblanc_id",
                            "display_name",
                            "begin_date",
                            "end_date",
                            "last_seen_at",
                            "last_seen_run",
                        )
                    },
                    "상태": item.get("effective_lifecycle_status", item.get("lifecycle_status")),
                }
                for item in registry.list_lifecycle(include_archived=True)
            ],
            width="stretch",
            hide_index=True,
        )
    st.caption(
        "보관·종료는 별도 폴더로 복사하는 과정이 아닙니다. 기존 SQLite 실행기록과 PDF/Chroma는 지정한 저장 폴더에 그대로 두고 상태만 표시합니다."
    )
