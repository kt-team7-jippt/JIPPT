"""저장된 필드와 질문 조건을 비교해 후보를 좁힙니다."""
from __future__ import annotations
from notice_json import stable_json as _json
import hashlib
import re
import json
from functools import lru_cache
from pathlib import Path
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

# 행정구역은 시군과 하위 구를 구분합니다. 공백 없는 표기도 지역 코드로 복원합니다.
@lru_cache(maxsize=1)
def _district_catalog():
    rows = json.loads(Path(__file__).with_name("region_codes.json").read_text(encoding="utf-8"))
    return { (region_key(r["광역시도"]), re.sub(r"\s+", "", r["시군구"])): r["시군구"]
             for r in rows }


def district_path(value, province=None):
    value = " ".join(_text(value).split())
    if not value:
        return ""
    compact = value.replace(" ", "")
    catalog = _district_catalog()
    candidates = {name for (region, key), name in catalog.items()
                  if key == compact and (not province or region == region_key(province))}
    if len(candidates) == 1:
        return next(iter(candidates))
    return value


def district_choices(value, province=None):
    path = district_path(value, province)
    parts = path.split()
    if not parts:
        return []
    return [" ".join(parts[:i]) for i in range(1, len(parts) + 1)]


def district_relation(actual, wanted, province=None):
    """True=충족, False=다른 지역, None=상위 지역만 알아 하위 구는 미확인."""
    a, w = district_path(actual, province).split(), district_path(wanted, province).split()
    if not a or not w:
        return None
    if w == a[:len(w)] or (len(w) == 1 and len(a) > 1 and w[0] == a[-1]):
        return True
    if a == w[:len(a)]:
        return None
    # 구 이름만 있으면 상위 시를 함부로 추정하지 않습니다.
    if len(a) == 1 and len(w) > 1 and a[0] == w[-1]:
        return None
    if len(a) == 1 and a[0].endswith("시") and len(w) == 1 and w[0].endswith("구"):
        return None
    return False


def _row_district(record):
    raw = record.get("row") or {}
    province = raw.get("brtcNm")
    path = district_path(raw.get("signguNm"), province)
    address = _text(raw.get("fullAdres")).split()
    # 주소가 같은 시도부터 시작할 때만 실제 행정구역을 추출합니다.
    from_address = ""
    if address and region_key(address[0]) == region_key(province):
        tail = address[1:]
        if tail and tail[0].endswith(("시", "군", "구")):
            from_address = tail[0]
            if len(tail) > 1 and tail[0].endswith("시") and tail[1].endswith("구"):
                from_address += " " + tail[1]
    if path and from_address:
        if district_relation(from_address, path, province) is True:
            return from_address
        if district_relation(path, from_address, province) is True:
            return path
        return ""
    return path or from_address


def _common_district(rows):
    paths = [_row_district(r).split() for r in rows]
    if not paths or not all(paths):
        return ""
    common = []
    for values in zip(*paths):
        if len(set(values)) != 1:
            break
        common.append(values[0])
    return " ".join(common)


def _district_field(record, value, scope="notice_wide"):
    field = _api_field("signguNm", record)
    raw = record.get("row") or {}
    field.update(raw_value=value, applicability_scope=scope,
                 evidence_quote="API 시군구: " + _text(raw.get("signguNm")) +
                                " / 주소: " + _text(raw.get("fullAdres")))
    return field


def _fact_values(facts, keys):
    return {_norm("label", f.get("value")) for f in facts
            if f.get("field_name") in keys and f.get("confidence_status") == "explicit"
            and not _text(f.get("condition")) and _text(f.get("value"))}


def _option_api_matches(fields, facts, notice_rows):
    """동일 공고 안에서 명시된 단지/주소 또는 두 금액으로만 후보를 좁힙니다."""
    complexes = _fact_values(facts, {"complex_name", "hsmpNm", "단지명"})
    addresses = _fact_values(facts, {"address", "fullAdres", "주소"})
    if len(complexes) > 1 or len(addresses) > 1:
        return [], [], "ambiguous_identity"
    identity = []
    def complex_matches(value):
        name = _norm("label", value) or ""
        if name in complexes:
            return True
        # PDF 블록 표기 B1BL(2단지)와 API 단지명 하남감일 2단지를 대조.
        # 숫자만 같은 일반 이름은 허용하지 않으며 후보는 동일 공고로 제한합니다.
        for pdf_name in complexes:
            suffix = re.fullmatch(r"[a-z0-9-]+bl\((\d+)단지\)", pdf_name)
            if suffix and re.search(r"(?<!\d)" + suffix.group(1) + r"단지$", name):
                return True
        return False
    if complexes or addresses:
        identity = [r for r in notice_rows
                    if (not complexes or complex_matches((r.get("row") or {}).get("hsmpNm")))
                    and (not addresses or _norm("label", (r.get("row") or {}).get("fullAdres")) in addresses)]
    amounts = {}
    for key in MONEY:
        vals = {_norm(key, f["raw_value"], f.get("unit_text")) for f in fields
                if f["field_name"] == key and f["source_type"] == "pdf"
                and f["validation_status"] == "verified"}
        if len(vals) == 1:
            interval = next(iter(vals))
            if interval and interval[0] == interval[1]:
                amounts[key] = interval[0]
    # 수집 API 금액은 원 단위로 대조합니다. 0원 보증금은 확인되지 않은 값으로 취급.
    matches = []
    if len(amounts) == 2 and amounts["rentGtn"] > 0:
        for r in identity if (complexes or addresses) else notice_rows:
            raw = r.get("row") or {}
            try:
                if all(re.fullmatch(r"[0-9][0-9,]*(?:\.[0-9]+)?", _text(raw.get(k)))
                       and abs(float(_text(raw[k]).replace(",", "")) / 10000 - v) < 0.0000001
                       for k, v in amounts.items()):
                    matches.append(r)
            except (ValueError, TypeError):
                continue
    if len({_json(r["row"]) for r in matches}) == 1:
        return matches, identity or matches, "complex_and_money" if identity else "unique_money_pair"
    # 단지의 모든 API 행이 같은 주소이면 위치만 연결하고 금액·공급형은 복사하지 않습니다.
    return [], identity, ("complex_location" if identity else
                          "identity_unmatched" if complexes or addresses else "unresolved")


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
        "evidence_quote": _text(fact.get("evidence_quote")) or value,
    }

# API 필드와 출처 구성
def _api_field(key, saved_api_row):
    value = _text((saved_api_row.get("row") or {}).get(key))
    rid = str(saved_api_row["row_id"])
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

# 수집 출처가 유일한 경우만 제목의 표현 차이를 보조 근거로 대조합니다.
def _notice_title(value):
    value = _text(value)
    value = re.sub(r"^(?:19|20)\d{6}[_\s-]*|^(?:19|20)\d{2}년?\s*", "", value)
    value = re.sub(r"\s+|공고|주택", "", value)
    return value


def _document_notice_id(doc, by_pid):
    pids = set(map(str, doc.get("pblanc_ids") or []))
    ids, titles, normalized_titles = set(), set(), set()
    linkage_facts = []
    verified_source = (
        len(pids) == 1 and not doc.get("provisional") and
        set(map(str, doc.get("source_verified_pids") or [])) == pids
    )
    for page in doc.get("pages") or []:
        for element in page.get("elements") or []:
            for fact in element.get("facts") or []:
                if fact.get("confidence_status") != "explicit":
                    continue
                key = _text(fact.get("field_name")).casefold()
                if str(page.get("page_number") or "").isdigit():
                    linkage_facts.append({"field_name": key, "source_page": int(page["page_number"]),
                        "raw_value": fact.get("value"), "subject": fact.get("subject"),
                        "condition_text": fact.get("condition")})
                if _text(fact.get("condition")):
                    continue
                value = _text(fact.get("value"))
                if key in {"pblanc_id", "pblancid"} and value:
                    is_date = bool(re.fullmatch(r"\d{4}\s*[.년/-]\s*\d{1,2}\s*[.월/-]\s*\d{1,2}\s*[.일]?", value))
                    if not is_date and re.fullmatch(r"(?:19|20)\d{6}", value) and value not in pids:
                        try:
                            datetime.strptime(value, "%Y%m%d")
                            is_date = True
                        except ValueError:
                            pass
                    if not is_date:
                        ids.add(value)
                if key == "notice_name" and value:
                    for pid in pids:
                        names = [(r.get("row") or {}).get("pblancNm") for r in by_pid.get(pid, [])]
                        if _norm("label", value) in {_norm("label", n) for n in names}:
                            titles.add(pid)
                        if _notice_title(value) and _notice_title(value) in {_notice_title(n) for n in names}:
                            normalized_titles.add(pid)
    if ids and (len(ids) != 1 or not ids <= pids):
        # LH 공급공고번호와 MyHome ID는 서로 다른 식별자일 수 있다.
        # 유일한 현재 출처 + 정규화 제목 + 서로 다른 숫자 형식이 모두 확인될 때만 허용.
        external_id = (len(ids) == 1 and all(re.fullmatch(r"\d{9,}", i) for i in ids)
                       and all(re.fullmatch(r"\d{1,8}", i) for i in pids)
                       and not ids.intersection(by_pid))
        if verified_source and external_id and normalized_titles == pids:
            ids = set()
        elif verified_source and external_id:
            # I-C: 출처가 유일하게 확인된 경우에만 제목 유사도와 명시된 접수기간을 보조 근거로 사용.
            from notice_linkage import dates, date_value, similarity, title_grade
            pid = next(iter(pids))
            names = [f["raw_value"] for f in linkage_facts
                     if f["field_name"] == "notice_name" and f["source_page"] <= 2]
            records = [r.get("row") or {} for r in by_pid.get(pid, [])]
            pairs = {(date_value(r.get("beginDe")), date_value(r.get("endDe"))) for r in records}
            scores = [similarity(r.get("pblancNm"), n) for r in records for n in names
                      if not (title_grade(r.get("pblancNm")) and title_grade(n)
                              and title_grade(r.get("pblancNm")) != title_grade(n))]
            if scores and max(scores) >= .75 and dates(linkage_facts) & pairs:
                ids = set()
            else:
                return None
        else:
            return None
    evidence = ids | titles
    if not evidence and len(pids) == 1 and (not doc.get("shared_source") or verified_source):
        return next(iter(pids))
    return next(iter(evidence)) if len(evidence) == 1 else None


# 주택별 PDF 검색 후보 구성
def build_pdf_search_offers(group_rows, pdf_documents, scope_id, run_id, *, link_notes=None):
    rows_by_notice = {}
    for saved_api_row in group_rows:
        rows_by_notice.setdefault(str(saved_api_row.get("pblanc_id") or ""), []).append(saved_api_row)
    pdf_offers = []
    seen = {}
    for pdf_document in pdf_documents:
        digest = _text(pdf_document.get("sha256"))
        notice_id = _document_notice_id(pdf_document, rows_by_notice)
        if not digest or not notice_id or not pdf_document.get("pages"):
            continue
        notice_rows = rows_by_notice.get(notice_id, [])
        if not notice_rows:
            continue
        common = []
        options = []
        for page in pdf_document.get("pages") or []:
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
                        pdf_document,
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
                        address_value = None
                        if not key and fact.get("field_name") in {"address", "fullAdres", "주소"}:
                            tokens = _text(fact.get("value")).split()
                            if len(tokens) >= 2:
                                prefix = tokens[1]
                                if len(tokens) >= 3 and prefix.endswith("시") and tokens[2].endswith("구"):
                                    prefix += " " + tokens[2]
                                if (region_key(tokens[0]), prefix.replace(" ", "")) in _district_catalog():
                                    address_value = prefix
                                    key = "signguNm"
                        if not key:
                            continue
                        fid = _option_fact_id(oid, index, fact)
                        fields.append(
                            _pdf_field(
                                key,
                                {**fact, "value": address_value} if address_value else fact,
                                "pdf_fact:" + fid,
                                pdf_document,
                                number,
                                eid,
                                oid,
                                fid,
                                opt.get("label"),
                            )
                        )
                        if address_value:
                            fields[-1]["evidence_quote"] = _text(fact.get("value"))
                    if fields:
                        options.append((oid, _text(opt.get("label")), fields, opt.get("facts") or []))
        # 공고 전체에 적용되는 항목만 공유하고 주택별 금액은 분리합니다.
        if options:
            common = [f for f in common if f["field_name"] in NOTICE_COMMON]
            groups = [
                (oid, label, fields + [dict(f) for f in common
                  if not any(g["field_name"] == f["field_name"] and g["validation_status"] == "verified"
                             for g in fields)], facts) for oid, label, fields, facts in options
            ]
        else:
            groups = [("notice", "", common, [])] if common else []
        common_api = {}
        for key in NOTICE_COMMON:
            if key == "signguNm":
                continue
            values = [_text((record.get("row") or {}).get(key)) for record in notice_rows]
            if values and all(values) and len(set(values)) == 1:
                if key not in {"beginDe", "endDe"} or _norm(key, values[0]) is not None:
                    common_api[key] = _api_field(key, notice_rows[0])
        city = _common_district(notice_rows)
        if city:
            common_api["signguNm"] = _district_field(notice_rows[0], city)
        rows_by_type = {}
        for saved_api_row in notice_rows:
            key = _norm("houseTyNm", (saved_api_row.get("row") or {}).get("houseTyNm"))
            if key is not None:
                rows_by_type.setdefault(key, []).append(saved_api_row)
        type_group_counts = {}
        for _, _, fs, _ in groups:
            for key in {
                _norm("houseTyNm", f["raw_value"])
                for f in fs
                if f["field_name"] == "houseTyNm" and f["validation_status"] == "verified"
            }:
                type_group_counts[key] = type_group_counts.get(key, 0) + 1
        # 진단 정보만 수집합니다. 아래의 실제 연결 조건에는 영향을 주지 않습니다.
        if link_notes is not None:
            for record in notice_rows:
                house = (record.get("row") or {}).get("houseTyNm")
                key = _norm("houseTyNm", house)
                if not groups:
                    reason = "PDF에서 필터에 쓸 선택지나 공통 항목을 찾지 못함"
                elif not key:
                    reason = "API의 주택 유형(houseTyNm)이 비어 있음"
                elif not type_group_counts.get(key):
                    reason = f"API 주택 유형 {house}와 일치하는 검증된 PDF 유형이 없음"
                elif type_group_counts[key] > 1:
                    reason = f"같은 주택 유형의 PDF 선택지가 {type_group_counts[key]}개라 한 곳으로 특정할 수 없음"
                elif len({_json(r["row"]) for r in rows_by_type[key]}) > 1:
                    reason = "같은 주택 유형에 서로 다른 API 원본이 여러 개라 연결을 확정할 수 없음"
                else:
                    continue
                link_notes.setdefault(record["row_id"], []).append(reason)
        for oid, label, original_fields, option_facts in groups:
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
                if f["source_type"] == "pdf" and f["field_name"] == "houseTyNm" and f["validation_status"] == "verified"
            }
            matches = [record for key in type_values for record in rows_by_type.get(key, [])]
            unique_raw = {_json(record.get("row") or {}) for record in matches}
            same_type_options = sum(type_group_counts.get(key, 0) for key in type_values)
            linked = matches if len(unique_raw) == 1 and same_type_options == 1 else []
            money_link, location_rows, link_method = _option_api_matches(fields, option_facts, notice_rows)
            if money_link:
                linked = money_link
            elif location_rows or link_method in {"ambiguous_identity", "identity_unmatched"}:
                # 단지명 연결을 금액/공급형 일치로 오인하지 않습니다.
                linked = []
            elif linked:
                link_method = "unique_housing_type"
            if not options and len(notice_rows) == 1:
                linked = notice_rows
                link_method = "single_notice_row"
            # 선택지의 위치는 단지 또는 실제 금액 매칭에서 얻은 주소로 좁힙니다.
            location_rows = linked or location_rows
            if location_rows and not any(f["field_name"] == "houseTyNm" for f in fields):
                types = [_text((r.get("row") or {}).get("houseTyNm")) for r in location_rows]
                if types and all(types) and len(set(types)) == 1:
                    type_field = _api_field("houseTyNm", location_rows[0])
                    type_field["applicability_scope"] = "option_specific"
                    fields.append(type_field)
            location = _common_district(location_rows) if location_rows else ""
            if location:
                # PDF 자체 지역 근거가 있는 경우 충돌을 숨기지 않습니다.
                pdf_districts = [f for f in fields if f["source_type"] == "pdf"
                                 and f["field_name"] == "signguNm" and f["validation_status"] == "verified"]
                if not pdf_districts or all(district_relation(location, f["raw_value"]) is True
                                            for f in pdf_districts):
                    fields = [f for f in fields if not (f["source_type"] == "api" and f["field_name"] == "signguNm")]
                    fields.append(_district_field(location_rows[0], location, "option_specific"))
                elif any(district_relation(location, f["raw_value"]) is False for f in pdf_districts):
                    conflicts.add("signguNm")
                    for f in pdf_districts:
                        f.update(validation_status="conflict", comparison_status="conflict")
                    loc_field = _district_field(location_rows[0], location, "option_specific")
                    loc_field.update(validation_status="conflict", comparison_status="conflict")
                    fields.append(loc_field)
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
                        same = left == right
                        if key == "signguNm":
                            same = district_relation(_row_district(linked[0]), field["raw_value"], raw.get("brtcNm")) is True
                            if same:
                                # 상위 시와 하위 구는 충돌이 아니므로 필드를 중복 생성하지 않습니다.
                                field["comparison_status"] = "match"
                                continue
                        field["comparison_status"] = "match" if same else "conflict"
                        if not same:
                            field["validation_status"] = "conflict"
                            conflicts.add(key)
                        api_field = _api_field(key, linked[0])
                        api_field["comparison_status"] = field["comparison_status"]
                        if not same:
                            api_field["validation_status"] = "conflict"
                        fields.append(api_field)
            # 같은 PDF와 공고 안에서 동일한 공급조건만 중복 제거합니다.
            signature = (
                notice_id,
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
                + hashlib.sha256(f"{run_id}|pdf-led-v1|{notice_id}|{digest}|{oid}".encode()).hexdigest()[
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
            for saved_api_row in linked:
                rid = str(saved_api_row["row_id"])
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
            pdf_offers.append(
                {
                    "offer_id": oid,
                    "run_id": run_id,
                    "scope_id": scope_id,
                    "proposal_key": "pdf-led-" + oid,
                    "operation": "split" if options else "keep",
                    "display_name": _text((notice_rows[0].get("row") or {}).get("pblancNm")) or notice_id,
                    "applicability_scope": "option_specific" if options else "notice_wide",
                    "option_label": label or None,
                    "pblanc_ids": [notice_id],
                    "status": "ready_for_filter" if searchable else "needs_review",
                    "search_eligible": searchable,
                    "decision_confidence": "high" if searchable else "low",
                    "fields": fields,
                    "sources": sources,
                    "documents": [
                        {
                            "sha256": digest,
                            "pblanc_id": notice_id,
                            "relation_status": (
                                "provisional"
                                if pdf_document.get("provisional") or not pdf_document.get("complete")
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
                        "linked_api_row_ids": [str(r["row_id"]) for r in linked],
                        "api_link_method": link_method,
                        "location_api_row_ids": [str(r["row_id"]) for r in location_rows],
                        "common_district_api_row_ids": [str(r["row_id"]) for r in notice_rows] if city else [],
                        "location_addresses": sorted({_text((r.get("row") or {}).get("fullAdres"))
                                                       for r in location_rows if _text((r.get("row") or {}).get("fullAdres"))}),
                        "correction_check_uncertain": bool(pdf_document.get("provisional")),
                        "partial_parse": not bool(pdf_document.get("complete")),
                    },
                    "model_name": "python_pdf_led_v1",
                }
            )
            seen[signature] = pdf_offers[-1]
    return pdf_offers

# 관련 페이지로 추가 검토 범위 제한
def targeted_context(group_rows, pdf_documents, max_pages=6, max_chars=45000):
    if not group_rows or len(group_rows) > 20 or len(pdf_documents) != 1:
        return None
    pids = {str(r.get("pblanc_id") or "") for r in group_rows}
    if len(pids) != 1 or "" in pids:
        return None
    pid = next(iter(pids))
    selected_docs = []
    total_pages = 0
    keywords = re.compile(
        r"보증금|임대료|월세|주택형|주택\s*유형|공급\s*유형|모집\s*기간|접수\s*기간|지역|소재지|신청\s*기간"
    )
    for doc in pdf_documents:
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
        {**saved_api_row, "row": {k: v for k, v in (saved_api_row.get("row") or {}).items() if k in allowed}}
        for saved_api_row in group_rows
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
            return "no_match", ["광역시도 조건 불일치 또는 지역 근거 없음"]
        district = filters.get("signguNm")
        locations = [f.get("raw_value") for f in fields
                     if f.get("filter_key", f.get("field_name")) == "signguNm"]
        if district and locations and all(district_relation(v, district, region) is False for v in locations):
            return "no_match", ["시군구 조건 불일치"]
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
        if key == "signguNm":
            specific = [f for f in valid if f.get("applicability_scope") == "option_specific"]
            if specific:
                # 공고 단위 상위 지역은 개별 선택지의 하위 지역을 무효화하지 않습니다.
                valid = [f for f in valid if f in specific or not any(
                    district_relation(g["raw_value"], f["raw_value"], filters.get("brtcNm")) is True
                    for g in specific)]
                candidates = [f for f in candidates if f in valid or f.get("validation_status") != "verified"]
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
            if key == "signguNm":
                return district_relation(value, wanted, filters.get("brtcNm"))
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
            return "no_match", [key + " 조건 불일치"]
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
            return "no_match", [key + " 기간 불일치"]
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
            return "no_match", [key + " 금액 범위 불일치"]
        if state == "unknown":
            reasons.append(key + " 미확인·충돌")
    if not offer.get("search_eligible") and not reasons:
        reasons.append("검색 행의 근거 확인 필요")
    if validation.get("partial_parse"):
        reasons.append("PDF 일부 페이지 미확인")
    if validation.get("correction_check_uncertain"):
        reasons.append("정정 여부·현재본 확인 필요")
    return ("possible", reasons) if reasons else ("match", [])
