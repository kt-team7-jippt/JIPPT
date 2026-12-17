"""저장된 필드와 질문 조건을 비교해 후보를 좁힙니다."""
from __future__ import annotations
from notice_json import stable_json as _json
import hashlib
import re
from datetime import datetime
from notice_offers import (
    UI_FILTER_API_FIELDS,
    _global_fact_id,
    _option_fact_id,
    build_source_refs,
    _option_id,
    ui_filter_key,
)
NOTICE_COMMON = {"brtcNm", "signguNm", "beginDe", "endDe"}
MONEY = {"rentGtn", "mtRntchrg"}

# 값을 텍스트로 정리
def _text(value):
    return "" if value is None else str(value).strip()

# 지역명 접미사 표준화
def region_key(value):
    text = re.sub(r"\s+", "", _text(value))
    if not text:
        return None
    short = re.sub(r"(?:특별자치도|특별자치시|특별시|광역시|도|시)$", "", text)
    return {
        "충청북": "충북",
        "충청남": "충남",
        "경상북": "경북",
        "경상남": "경남",
        "전라북": "전북",
        "전라남": "전남",
    }.get(short, short)

# 비교용 값 정리
def _norm(key, value, unit=None):
    text = _text(value)
    if not text:
        return None
    if key == "brtcNm":
        return region_key(text)
    if key in {"beginDe", "endDe"}:
        digits = re.sub(r"\D", "", text)
        if len(digits) != 8:
            return None
        try:
            return datetime.strptime(digits, "%Y%m%d").date().isoformat()
        except ValueError:
            return None
    if key in MONEY:
        if re.search(r"이상|이하|초과|미만|약\s*[0-9]|최대|최소|전환|별도", text):
            return None
        from notice_registry import _pdf_money_interval_manwon
        interval = _pdf_money_interval_manwon(text, unit)
        return tuple(round(x, 6) for x in interval) if interval else None
    return re.sub(r"\s+", "", text).casefold()

# PDF에서 추출한 필드 구성
def _pdf_field(
    key,
    fact,
    ref,
    doc,
    page,
    element,
    option=None,
    fact_id=None,
    option_label=None,
    global_context=False,
):
    value = _text(fact.get("value"))
    unit = fact.get("unit")
    condition = fact.get("condition")
    confidence = _text(fact.get("confidence_status")) or "ambiguous"
    # 조건부 금액이나 읽을 수 없는 값은 검토용으로 남깁니다.
    subject = _text(fact.get("subject"))
    label = _text(option_label)
    global_subject = _norm("label", subject) in {"공고전체", "공고공통", "전체공통", "공통", "전체"}
    if option:
        scope_ok = (
            not subject
            or global_subject
            or bool(label and _norm("label", subject) == _norm("label", label))
        )
    else:
        scope_ok = global_subject or (
            not subject and (key not in MONEY | {"houseTyNm", "suplyTyNm"} or global_context)
        )
    condition_ok = not _text(condition) or bool(
        option and label and _norm("label", condition) == _norm("label", label)
    )
    usable = (
        confidence == "explicit"
        and condition_ok
        and scope_ok
        and _norm(key, value, unit) is not None
    )
    return {
        "field_name": key,
        "raw_value": value,
        "unit_text": unit,
        "condition_text": condition,
        "subject": fact.get("subject"),
        "applicability_scope": "option_specific" if option else "notice_wide",
        "source_type": "pdf",
        "source_ref_ids": [ref],
        "source_api_row_id": None,
        "api_field_name": None,
        "sha256": doc["sha256"],
        "page_number": page,
        "element_id": element,
        "option_id": option,
        "fact_id": fact_id,
        "comparison_status": "pdf_only",
        "confidence": confidence,
        "validation_status": "verified" if usable else "ambiguous",
        "evidence_quote": value,
    }

# API 필드와 출처 구성
def _api_field(key, row):
    value = _text((row.get("row") or {}).get(key))
    rid = str(row["row_id"])
    return {
        "field_name": key,
        "raw_value": value,
        "unit_text": None,
        "condition_text": None,
        "applicability_scope": "notice_wide",
        "source_type": "api",
        "source_ref_ids": ["api:" + rid],
        "source_api_row_id": rid,
        "api_field_name": key,
        "sha256": None,
        "page_number": None,
        "element_id": None,
        "option_id": None,
        "fact_id": None,
        "comparison_status": "api_only",
        "confidence": "explicit",
        "validation_status": "verified",
        "evidence_quote": value,
    }

# 여러 근거의 일치 여부와 충돌 확인
def _coalesce(fields):
    grouped = {}
    for field in fields:
        if field["validation_status"] != "verified":
            continue
        key = field["field_name"]
        value = _norm(key, field["raw_value"], field.get("unit_text"))
        grouped.setdefault(key, set()).add(_json(value))
    conflicts = {key for key, values in grouped.items() if len(values) > 1}
    for field in fields:
        if field["field_name"] in conflicts:
            field["validation_status"] = "conflict"
            field["comparison_status"] = "conflict"
    return conflicts

# 공유 문서에 명시된 공고 ID 확인
def _document_notice_id(doc, by_pid):
    pids = set(map(str, doc.get("pblanc_ids") or []))
    ids, titles = set(), set()
    for page in doc.get("pages") or []:
        for element in page.get("elements") or []:
            for fact in element.get("facts") or []:
                if fact.get("confidence_status") != "explicit" or _text(fact.get("condition")):
                    continue
                key = _text(fact.get("field_name")).casefold()
                value = _text(fact.get("value"))
                if key in {"pblanc_id", "pblancid"} and value:
                    ids.add(value)
                if key == "notice_name" and value:
                    for pid in pids:
                        names = {
                            _norm("label", (r.get("row") or {}).get("pblancNm"))
                            for r in by_pid.get(pid, [])
                        }
                        if _norm("label", value) in names:
                            titles.add(pid)
    if ids and (len(ids) != 1 or not ids <= pids):
        return None
    evidence = ids | titles
    if not evidence and len(pids) == 1 and not doc.get("shared_source"):
        return next(iter(pids))
    return next(iter(evidence)) if len(evidence) == 1 else None

# 주택별 PDF 검색 후보 구성
def build_pdf_search_offers(rows, documents, scope_id, run_id):
    by_pid = {}
    for row in rows:
        by_pid.setdefault(str(row.get("pblanc_id") or ""), []).append(row)
    offers = []
    seen = {}
    for doc in documents:
        digest = _text(doc.get("sha256"))
        pid = _document_notice_id(doc, by_pid)
        if not digest or not pid or not doc.get("pages"):
            continue
        source_rows = by_pid.get(pid, [])
        if not source_rows:
            continue
        common = []
        options = []
        for page in doc.get("pages") or []:
            try:
                number = int(page["page_number"])
            except (KeyError, TypeError, ValueError):
                continue
            for element in page.get("elements") or []:
                eid = _text(element.get("element_id"))
                if not eid:
                    continue
                for fact in element.get("facts") or []:
                    key = ui_filter_key(fact.get("field_name"))
                    if not key:
                        continue
                    fid = _global_fact_id(digest, number, eid, fact)
                    context = _text(element.get("title")) + " " + _text(element.get("content"))
                    global_context = bool(
                        re.search(r"공고\s*(?:전체|공통)|전체\s*공통|공통\s*적용", context)
                    )
                    field = _pdf_field(
                        key,
                        fact,
                        "pdf_fact:" + fid,
                        doc,
                        number,
                        eid,
                        fact_id=fid,
                        global_context=global_context,
                    )
                    common.append(field)
                for opt in element.get("options") or []:
                    oid = _option_id(digest, number, eid, opt)
                    fields = []
                    for index, fact in enumerate(opt.get("facts") or []):
                        key = ui_filter_key(fact.get("field_name"))
                        if not key:
                            continue
                        fid = _option_fact_id(oid, index, fact)
                        fields.append(
                            _pdf_field(
                                key,
                                fact,
                                "pdf_fact:" + fid,
                                doc,
                                number,
                                eid,
                                oid,
                                fid,
                                opt.get("label"),
                            )
                        )
                    if fields:
                        options.append((oid, _text(opt.get("label")), fields))
        # 공고 전체에 적용되는 항목만 공유하고 주택별 금액은 분리합니다.
        if options:
            common = [f for f in common if f["field_name"] in NOTICE_COMMON]
            groups = [
                (oid, label, fields + [dict(f) for f in common]) for oid, label, fields in options
            ]
        else:
            groups = [("notice", "", common)] if common else []
        common_api = {}
        for key in NOTICE_COMMON:
            values = [_text((r.get("row") or {}).get(key)) for r in source_rows]
            if values and all(values) and len(set(values)) == 1:
                if key not in {"beginDe", "endDe"} or _norm(key, values[0]) is not None:
                    common_api[key] = _api_field(key, source_rows[0])
        rows_by_type = {}
        for row in source_rows:
            key = _norm("houseTyNm", (row.get("row") or {}).get("houseTyNm"))
            if key is not None:
                rows_by_type.setdefault(key, []).append(row)
        type_group_counts = {}
        for _, _, fs in groups:
            for key in {
                _norm("houseTyNm", f["raw_value"])
                for f in fs
                if f["field_name"] == "houseTyNm" and f["validation_status"] == "verified"
            }:
                type_group_counts[key] = type_group_counts.get(key, 0) + 1
        for oid, label, original_fields in groups:
            fields = [dict(f) for f in original_fields]
            conflicts = _coalesce(fields)
            pdf_keys = {f["field_name"] for f in fields if f["validation_status"] == "verified"}
            if not any(f["source_type"] == "pdf" for f in fields):
                continue
            # 명확한 공통 항목만 사용하고 연결되지 않은 API 행의 금액이나 유형은 복사하지 않습니다.
            for key in sorted(common_api):
                if key in {f["field_name"] for f in fields}:
                    continue
                fields.append(dict(common_api[key]))
            # 양쪽에서 같은 선택지가 하나로 확정될 때만 대조하며 중복 원본도 유지합니다.
            type_values = {
                _norm("houseTyNm", f["raw_value"])
                for f in fields
                if f["field_name"] == "houseTyNm" and f["validation_status"] == "verified"
            }
            matches = [r for key in type_values for r in rows_by_type.get(key, [])]
            unique_raw = {_json(r.get("row") or {}) for r in matches}
            same_type_options = sum(type_group_counts.get(key, 0) for key in type_values)
            linked = matches if len(unique_raw) == 1 and same_type_options == 1 else []
            if not options and len(source_rows) == 1:
                linked = source_rows
            if linked:
                raw = linked[0].get("row") or {}
                for field in fields:
                    key = field["field_name"]
                    api_value = _text(raw.get(key))
                    if (
                        field["source_type"] != "pdf"
                        or field["validation_status"] != "verified"
                        or not api_value
                    ):
                        continue
                    # 두 가지 단위 해석을 대조하고 모두 맞지 않으면 충돌로 기록합니다.
                    if key in MONEY:
                        interval = _norm(key, field["raw_value"], field.get("unit_text"))
                        numeric = re.fullmatch(r"[0-9][0-9,]*(?:\.[0-9]+)?", api_value)
                        if interval and numeric:
                            amount = float(api_value.replace(",", ""))
                            possible = (amount / 10000, amount)
                            if not any(interval[0] <= n <= interval[1] for n in possible):
                                field["comparison_status"] = "conflict"
                                field["validation_status"] = "conflict"
                                conflicts.add(key)
                                api_field = _api_field(key, linked[0])
                                api_field.update(
                                    comparison_status="conflict", validation_status="conflict"
                                )
                                fields.append(api_field)
                                continue
                        field["comparison_status"] = "api_unit_unconfirmed"
                        continue
                    left = _norm(key, field["raw_value"], field.get("unit_text"))
                    right = _norm(key, api_value)
                    if left is not None and right is not None:
                        field["comparison_status"] = "match" if left == right else "conflict"
                        if left != right:
                            field["validation_status"] = "conflict"
                            conflicts.add(key)
                        api_field = _api_field(key, linked[0])
                        api_field["comparison_status"] = field["comparison_status"]
                        if left != right:
                            api_field["validation_status"] = "conflict"
                        fields.append(api_field)
            # 같은 PDF와 공고 안에서 동일한 공급조건만 중복 제거합니다.
            signature = (
                pid,
                digest,
                label,
                tuple(
                    sorted(
                        (
                            f["field_name"],
                            f["raw_value"],
                            _text(f.get("unit_text")),
                            _text(f.get("condition_text")),
                            _text(f.get("subject")),
                        )
                        for f in fields
                        if f["source_type"] == "pdf"
                    )
                ),
            )
            if signature in seen:
                previous = seen[signature]
                previous["validation_json"]["duplicate_pdf_occurrences"] = (
                    previous["validation_json"].get("duplicate_pdf_occurrences", 1) + 1
                )
                for f in fields:
                    if f["source_type"] == "pdf":
                        previous["sources"].append(
                            {
                                "source_type": "pdf_fact",
                                "source_ref_id": f["source_ref_ids"][0],
                                "sha256": digest,
                                "option_id": f.get("option_id"),
                                "fact_id": f.get("fact_id"),
                                "page_number": f.get("page_number"),
                                "evidence_quote": f.get("evidence_quote"),
                                "validation_status": "verified",
                                "source_json": {},
                            }
                        )
                continue
            oid = (
                "offer:"
                + hashlib.sha256(f"{run_id}|pdf-led-v1|{pid}|{digest}|{oid}".encode()).hexdigest()[
                    :24
                ]
            )
            sources = []
            for f in fields:
                for ref in f["source_ref_ids"]:
                    sources.append(
                        {
                            "source_type": "pdf_fact" if f["source_type"] == "pdf" else "api_row",
                            "source_ref_id": ref,
                            "row_id": f.get("source_api_row_id"),
                            "sha256": f.get("sha256"),
                            "option_id": f.get("option_id"),
                            "fact_id": f.get("fact_id"),
                            "page_number": f.get("page_number"),
                            "source_url": None,
                            "evidence_quote": f.get("evidence_quote"),
                            "validation_status": "verified",
                            "source_json": {},
                        }
                    )
            for row in linked:
                rid = str(row["row_id"])
                sources.append(
                    {
                        "source_type": "api_row",
                        "source_ref_id": "api:" + rid,
                        "row_id": rid,
                        "validation_status": "verified",
                        "source_json": {},
                    }
                )
            usable = {f["field_name"] for f in fields if f["validation_status"] == "verified"}
            searchable = bool(usable & pdf_keys) and "brtcNm" in usable
            missing = sorted(set(UI_FILTER_API_FIELDS) - usable)
            offers.append(
                {
                    "offer_id": oid,
                    "run_id": run_id,
                    "scope_id": scope_id,
                    "proposal_key": "pdf-led-" + oid,
                    "operation": "split" if options else "keep",
                    "display_name": _text((source_rows[0].get("row") or {}).get("pblancNm")) or pid,
                    "applicability_scope": "option_specific" if options else "notice_wide",
                    "option_label": label or None,
                    "pblanc_ids": [pid],
                    "status": "ready_for_filter" if searchable else "needs_review",
                    "search_eligible": searchable,
                    "decision_confidence": "high" if searchable else "low",
                    "fields": fields,
                    "sources": sources,
                    "documents": [
                        {
                            "sha256": digest,
                            "pblanc_id": pid,
                            "relation_status": (
                                "provisional"
                                if doc.get("provisional") or not doc.get("complete")
                                else "current"
                            ),
                        }
                    ],
                    "proposal_json": {"projection": "pdf_led_v1"},
                    "validation_json": {
                        "projection": "pdf_led_v1",
                        "missing_fields": missing,
                        "conflict_fields": sorted(conflicts),
                        "api_row_linked": bool(linked),
                        "correction_check_uncertain": bool(doc.get("provisional")),
                        "partial_parse": not bool(doc.get("complete")),
                    },
                    "model_name": "python_pdf_led_v1",
                }
            )
            seen[signature] = offers[-1]
    return offers

# 관련 페이지로 추가 검토 범위 제한
def targeted_context(rows, documents, max_pages=6, max_chars=45000):
    if not rows or len(rows) > 20 or len(documents) != 1:
        return None
    pids = {str(r.get("pblanc_id") or "") for r in rows}
    if len(pids) != 1 or "" in pids:
        return None
    pid = next(iter(pids))
    selected_docs = []
    total_pages = 0
    keywords = re.compile(
        r"보증금|임대료|월세|주택형|주택\s*유형|공급\s*유형|모집\s*기간|접수\s*기간|지역|소재지|신청\s*기간"
    )
    for doc in documents:
        if (
            doc.get("provisional")
            or doc.get("shared_source")
            or not doc.get("complete")
            or set(map(str, doc.get("pblanc_ids") or [])) != {pid}
        ):
            return None
        pages = {int(p["page_number"]): p for p in doc.get("pages", []) if p.get("page_number")}
        selected = {}
        for number, page in pages.items():
            elements = [
                e
                for e in page.get("elements", [])
                if any(ui_filter_key(f.get("field_name")) for f in e.get("facts", []))
                or any(
                    ui_filter_key(f.get("field_name"))
                    for o in e.get("options", [])
                    for f in o.get("facts", [])
                )
                or keywords.search(
                    _text(e.get("title"))
                    + " "
                    + _text(e.get("content"))
                    + " "
                    + " ".join(map(str, e.get("column_paths") or e.get("columns") or []))
                )
            ]
            if elements:
                selected[number] = {
                    "page_number": number,
                    "elements": elements,
                    "possible_continuation": bool(page.get("possible_continuation")),
                }
                if page.get("possible_continuation"):
                    for neighbor in (number - 1, number + 1):
                        if neighbor in pages:
                            selected[neighbor] = {
                                "page_number": neighbor,
                                "elements": pages[neighbor].get("elements", []),
                                "possible_continuation": bool(
                                    pages[neighbor].get("possible_continuation")
                                ),
                            }
            if len(selected) > max_pages:
                return None
        if selected:
            total_pages += len(selected)
            selected_docs.append(
                {**doc, "pages": [selected[n] for n in sorted(selected)], "context_limited": True}
            )
    if not selected_docs or total_pages > max_pages:
        return None
    allowed = set(UI_FILTER_API_FIELDS) | {"pblancId", "pblancNm", "houseSn"}
    selected_rows = [
        {**row, "row": {k: v for k, v in (row.get("row") or {}).items() if k in allowed}}
        for row in rows
    ]
    safe_docs = [
        {**d, "pblanc_ids": sorted(map(str, d.get("pblanc_ids", [])))} for d in selected_docs
    ]
    refs = build_source_refs(selected_rows, selected_docs)
    payload = {
        "api_rows": [
            {
                "row_id": str(r.get("row_id") or ""),
                "row_index": r.get("row_index"),
                "pblanc_id": r.get("pblanc_id"),
                "fields": r.get("row") or {},
            }
            for r in selected_rows
        ],
        "page_link_evidence": [],
        "pdf_documents": safe_docs,
        "source_refs": [{"source_ref_id": key, **value} for key, value in refs.items()],
    }
    if len(_json(payload)) > max_chars:
        return None
    return selected_rows, selected_docs

# 조건 충족·불충족·미확인 구분
def evaluate_search_offer(offer, filters):
    from notice_registry import _int_value, _pdf_money_interval_manwon
    fields = offer.get("fields") or []
    reasons = []
    validation = offer.get("validation") or offer.get("validation_json") or {}
    if validation.get("api_only_review"):
        # API 지역은 검토용 힌트로만 사용하고 문서 근거와 구분합니다.
        region = filters.get("brtcNm")
        if not region or not any(
            f.get("filter_key", f.get("field_name")) == "brtcNm"
            and region_key(region) == region_key(f.get("raw_value"))
            for f in fields
        ):
            return "no_match", []
        return "possible", ["PDF 선택지 연결 미확인 · API 지역 기준 참고"]

    # 조건별 판정 결과 수집
    def test(key, predicate, region=False):
        candidates = [f for f in fields if f.get("filter_key", f.get("field_name")) == key]
        if not candidates:
            return "no" if region else "unknown"
        valid = [
            f
            for f in candidates
            if f.get("validation_status") == "verified"
            and f.get("applicability_scope") != "unknown"
        ]
        uncertain = len(valid) != len(candidates)
        decisions = []
        for field in valid:
            try:
                result = predicate(field)
            except (ValueError, TypeError, OverflowError):
                result = None
            if result is None:
                uncertain = True
            else:
                decisions.append(bool(result))
        if uncertain:
            if region and not any(predicate_safe(f, predicate) for f in candidates):
                return "no"
            return "unknown"
        if not decisions:
            return "no" if region else "unknown"
        if len(set(decisions)) > 1:
            return "unknown"
        return "yes" if decisions[0] else "no"

    # 값을 필터 판정에 쓸 수 있는지 확인
    def predicate_safe(field, predicate):
        try:
            return predicate(field) is True
        except (ValueError, TypeError, OverflowError):
            return False

    # 텍스트 조건 검사
    def text_test(key, wanted, exact=False, region=False):
        if not wanted:
            return True

        # 개별 조건 판정
        def pred(f):
            value = _text(f.get("raw_value"))
            if not value:
                return None
            if region:
                return region_key(value) == region_key(wanted)
            return value == wanted if exact else wanted in value
        state = test(key, pred, region)
        if state == "unknown":
            reasons.append(key + " 미확인·충돌")
        return state != "no"
    for key, exact, region in (
        ("brtcNm", False, True),
        ("signguNm", False, False),
        ("houseTyNm", True, False),
        ("suplyTyNm", True, False),
    ):
        if not text_test(key, filters.get(key), exact, region):
            return "no_match", []
    for key, boundary, wanted in (
        ("beginDe", "start", filters.get("date_end")),
        ("endDe", "end", filters.get("date_start")),
    ):
        if not wanted:
            continue

        # 날짜 범위 판정
        def date_pred(f, key=key, boundary=boundary, wanted=wanted):
            value = _norm(key, f.get("raw_value"))
            if value is None:
                return None
            return value <= str(wanted) if boundary == "start" else value >= str(wanted)
        state = test(key, date_pred)
        if state == "no":
            return "no_match", []
        if state == "unknown":
            reasons.append(key + " 미확인·충돌")
    for key, low_key, high_key in (
        ("rentGtn", "min_deposit_manwon", "max_deposit_manwon"),
        ("mtRntchrg", "min_monthly_rent_manwon", "max_monthly_rent_manwon"),
    ):
        low, high = filters.get(low_key), filters.get(high_key)
        if low is None and high is None:
            continue

        # 금액 범위 판정
        def money_pred(f, low=low, high=high):
            if f.get("source_type") == "api":
                value = _int_value(f.get("raw_value"))
                if value is None:
                    return None
                value = float(value) / (
                    10000 if filters.get("api_amount_unit", "원") == "원" else 1
                )
                interval = (value, value)
            else:
                interval = _pdf_money_interval_manwon(f.get("raw_value"), f.get("unit_text"))
            if interval is None:
                return None
            return (low is None or interval[1] >= float(low)) and (
                high is None or interval[0] <= float(high)
            )
        state = test(key, money_pred)
        if state == "no":
            return "no_match", []
        if state == "unknown":
            reasons.append(key + " 미확인·충돌")
    if not offer.get("search_eligible") and not reasons:
        reasons.append("검색 행의 근거 확인 필요")
    if validation.get("partial_parse"):
        reasons.append("PDF 일부 페이지 미확인")
    if validation.get("correction_check_uncertain"):
        reasons.append("정정 여부·현재본 확인 필요")
    return ("possible", reasons) if reasons else ("match", [])
