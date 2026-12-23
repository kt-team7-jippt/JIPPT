"""선택한 실행의 저장 기록만 대조합니다. 검색 판정을 바꾸거나 PDF를 다시 요청하지 않습니다."""
from collections import defaultdict
import streamlit as st


def api_only(offer):
    # 이전 DB의 fallback 행에는 api_only_review 플래그가 없습니다.
    if offer.get("validation", {}).get("api_only_review"):
        return True
    if any(f.get("source_type") == "pdf" for f in offer.get("fields", [])):
        return False
    proposal = offer.get("proposal")
    return offer.get("model_name") == "python_fallback" or bool(isinstance(proposal, dict) and proposal.get("fallback_reason"))


def collect_evidence(registry, run_id, saved_api_rows):
    """공고 ID를 기본으로 사용합니다. 페이지 조사 기록은 API 원문의 동일 URL로만 찾습니다."""
    records = defaultdict(lambda: {"links": [], "downloads": [], "pages": [], "correction": False})
    ids_by_url = defaultdict(set)
    for item in saved_api_rows:
        # 조사·첨부 이력이 전혀 없는 공고도 진단 대상에 포함합니다.
        records[str(item.get("pblanc_id"))]["has_api_row"] = True
        raw = item.get("row")
        url = raw.get("url") if isinstance(raw, dict) else None
        if url and item.get("pblanc_id"):
            ids_by_url[str(url).strip()].add(str(item["pblanc_id"]))
    for link in registry.mappings_for_run(run_id):
        records[str(link.get("pblanc_id"))]["links"].append(link)
    for event in registry.downloads_for_run(run_id):
        records[str(event.get("pblanc_id"))]["downloads"].append(event)
    for page in registry.inspections_for_run(run_id):
        ids = ids_by_url.get(str(page.get("url") or "").strip(), set())
        for pid in ids:
            records[pid]["pages"].append(page)
    for issue in registry.issues_for_run(run_id):
        if issue.get("entity_type") == "correction_check":
            records[str(issue["entity_id"])]["correction"] = True
    return records


def explain_link(record):
    """관찰된 증거와 다음 확인 위치를 반환합니다. 자료가 없을 때 원인을 추정하지 않습니다."""
    links = record["links"]
    reports = [p.get("report") or {} for p in record["pages"]]
    checks = [check for report in reports for check in report.get("download_checks") or []]
    errors = [str(x.get("error") or "") for x in checks + record["downloads"]]
    current = [x for x in links if x.get("current_status") == "current"
               and x.get("link_status") in ("confirmed", "shared_source")]
    if current:
        reason = "공고에 현재 PDF가 있음 · 이 원본 행은 PDF 선택지의 출처로 연결되지 않음"
        action = "PDF의 실제 주택 유형과 API houseTyNm, 같은 유형의 중복, 페이지 누락을 확인하세요."
    elif any(x.get("current_status") in ("review","provisional") for x in links):
        reason = "공고와 PDF의 연결 기록은 있으나 현재본 검토 중"
        action = "데이터 관리 → 정정본 확인에서 유효한 파일과 쪽을 확인하세요."
    elif links:
        reason = "이전본이거나 연결 검증이 끝나지 않은 PDF만 있음"
        action = "현재본·이전본 상태와 정정 공고의 공고 ID를 비교하세요."
    elif any(x.get("status") in ("valid_pdf","reused_cached_pdf","saved_parse_only") for x in record["downloads"]):
        reason = "다운로드 또는 저장본 기록은 있으나 이 공고에 PDF 연결 기록 없음"
        action = "첨부파일에 적힌 공고 ID와 연결 판정을 확인하세요."
    elif any("locator.click" in text.lower() and "timeout" in text.lower() for text in errors):
        reason = "PDF 버튼을 찾거나 클릭하는 중 시간 초과 · PDF 연결 기록 없음"
        action = "공고 원문에서 해당 파일의 내려받기 버튼 위치와 클릭 가능 여부를 확인하세요."
    elif any("timeout" in text.lower() or "시간 초과" in text for text in errors):
        reason = "공고 페이지에서 PDF 수신 시간 초과 · 이 공고에 연결된 파일 없음"
        action = "공고 페이지에서 실제 PDF 다운로드가 되는지, 파일 링크와 다운로드 방식을 확인하세요."
    elif any(errors) or any((r.get("summary") or {}).get("failed_downloads") for r in reports):
        reason = "첨부파일 수신 실패 기록 있음 · PDF 연결 기록 없음"
        action = "데이터 관리에서 페이지 조사 결과와 실패한 첨부파일을 확인하세요."
    elif any(p.get("status")=="failed_or_unconfirmed" for p in record["pages"]):
        reason = "공고 페이지 조사 실패 또는 미확인 · PDF 연결 기록 없음"
        action = "공고 URL과 페이지 조사 결과를 확인하세요."
    else:
        reason = "PDF 연결 기록 없음 · 저장된 기록만으로 원인 특정 불가"
        action = "공고 URL과 첨부 후보, 다운로드 기록을 차례로 확인하세요."
    if record["correction"] or any(r.get("correction_check_status")=="unconfirmed" for r in reports):
        reason += " · 정정 여부 미확인"
    return reason, action


def show_filter_debug(registry, run_id, saved_api_rows, saved_offers, decision_by_id,
                      matched_offers, possible_offers, filters, route):
    """검색 결과 바로 위에서 공고 하나와 공급 조건 한 행을 따라갑니다."""
    evidence = collect_evidence(registry, run_id, saved_api_rows)
    messages = {pid: explain_link(record) for pid, record in evidence.items()}
    candidate_ids = {str(pid) for offer in possible_offers for pid in offer["pblanc_ids"]}
    ids = {str(item["pblanc_id"]) for item in saved_api_rows if item.get("pblanc_id")}
    ordered_ids = sorted(ids, key=lambda pid: (pid not in candidate_ids, pid))
    if possible_offers and not matched_offers:
        st.warning(f"확정 0행 · 확인 필요 {len(possible_offers)}행. 원본 {len(saved_api_rows)}행을 읽었습니다. 아래에서 제외 이유를 확인하세요.")
    with st.expander("검색에서 왜 빠졌나요? · 공고별 원본 → PDF → 조건 판정", expanded=bool(possible_offers and not matched_offers)):
        st.caption(f"선택한 실행 {run_id[:8]} · API {len(saved_api_rows)}행 · 검색용 {len(saved_offers)}행 · 일치 {len(matched_offers)}행 · 확인 필요 {len(possible_offers)}행")
        if not ordered_ids:
            st.info("공고 ID가 있는 원본이 없습니다. 데이터 시점과 원본 저장 상태를 확인하세요.")
            return messages
        pid = st.selectbox("확인할 공고 ID", ordered_ids, key="inspect_pid")
        notice_rows = [r for r in saved_api_rows if str(r.get("pblanc_id")) == pid]
        offers = [o for o in saved_offers if pid in o["pblanc_ids"]]
        record = evidence[pid]
        st.write(f"① 원본 {len(notice_rows)}행 → ② 공고와 PDF 연결 {len(record['links'])}건 → ③ 검색 행 {len(offers)}개")
        for page in record["pages"]:
            report = page.get("report") or {}
            method = report.get("collection_method")
            if method == "C":
                st.caption("수집 기록 · LH HTML → 파일 ID → PDF 직접 수집. 현재본 승인과 검색 판정은 별도입니다.")
            elif method == "B":
                reason = report.get("http_direct_fallback_reason")
                st.caption("수집 기록 · 브라우저 조사" + (" · HTML 직접 수집 보류 사유 있음" if reason else ""))
                if reason:
                    st.text("브라우저로 넘어간 이유 · " + str(reason).splitlines()[0][:175])
            elif method == "A":
                st.caption("수집 기록 · AI 브라우저 조사")
            else:
                st.caption("해당 페이지 기록에 수집 방식이 없습니다. HTML 직접 수집 성공 여부는 알 수 없습니다.")
        if not offers:
            st.info("저장된 검색 행이 없습니다. 취소·무효 공고 또는 실행 중단 여부를 확인하세요.")
        else:
            by_id = {o["offer_id"]: o for o in offers}
            def label(oid):
                offer = by_id[oid]
                state = decision_by_id.get(oid, ("미평가", []))[0]
                name = offer.get("option_label") or ("API 원본만" if api_only(offer) else "공고 공통")
                return f"{name} · {state} · {oid[-8:]}"
            keys = sorted(by_id, key=lambda oid: decision_by_id.get(oid, ("", []))[0] != "possible")
            oid = st.selectbox("검색 행 한 건", keys, format_func=label, key="inspect_offer_" + pid)
            offer = by_id[oid]
            state, reasons = decision_by_id.get(oid, ("미평가", ["지역·입력 오류·공고 종료 여부 확인"]))
            included = any(item["offer_id"] == oid for item in matched_offers)
            st.write(f"저장 상태 {offer['status']} · 검색 허용 {offer['search_eligible']} · 질문 판정 {state} · 확정 결과 포함 {'예' if included else '아니요'}")
            if api_only(offer):
                cause, action = explain_link(record)
                st.warning(cause)
                for note in offer.get("validation", {}).get("link_notes", []):
                    st.write("선택지 대조 기록", note)
                st.write(action)
                st.caption("API 원본만 보존한 행입니다. 지역이 맞아도 이 행으로 월세나 신청 방법을 확정할 수 없습니다.")
            elif not included:
                check = offer.get("validation") or {}
                st.write("PDF 조건 확인", {"충돌": check.get("conflict_fields", []), "누락": check.get("missing_fields", []),
                                        "현재본 미확인": check.get("correction_check_uncertain"), "일부 파싱": check.get("partial_parse")})
            if reasons:
                st.write("이번 질문의 판정 사유", reasons)
            proposal = offer.get("proposal") or {}
            if isinstance(proposal,dict) and proposal.get("fallback_reason"):
                st.write("저장 당시 사유 (fallback_reason)", proposal["fallback_reason"])
            if offer.get("validation", {}).get("projection") == "pdf_led_v1":
                st.caption("저장 단계 · notice_field_search.py → build_pdf_search_offers → notice_offers.py → build_review_offers")
            else:
                st.caption("이전 형식의 저장 행입니다. 현재 버전의 기본 경로와 다를 수 있습니다. notice_pipeline.py → build_legacy_offers의 대조 조건을 참고하세요.")
            st.caption("검색 단계 · notice_query.py → evaluate_query_offer → notice_field_search.py → evaluate_search_offer")
            st.json({"질문 조건": filters, "답변 방식": route, "행 ID":oid,
                     "출처 원본 ID":sorted({s["row_id"] for s in offer["sources"] if s.get("row_id")}),
                     "검색 필드":[{k:f.get(k) for k in ("filter_key","raw_value","unit_text","source_type","page_number","validation_status")} for f in offer["fields"]],
                     "저장 검증 정보":offer["validation"]},expanded=False)
        st.caption("공고 ID에 저장된 원본과 파일입니다. 페이지 조사는 같은 URL을 공유하는 다른 공고의 시도도 포함할 수 있습니다.")
        st.json({"saved_api_rows":[{"row_id":r["row_id"],"row":r["row"]} for r in notice_rows],
                 "PDF":[{k:x.get(k) for k in ("file_name","current_status","link_status","page_count")} for x in record["links"]],
                 "조사 결과":[{"상태":x.get("status"),"정정 여부":(x.get("report") or {}).get("correction_check_status"),
                           "정정 확인 사유":(x.get("report") or {}).get("correction_check_reasons")} for x in record["pages"]]},expanded=False)
    return messages
