"""Read-only regional discovery using catalogue metadata and authorized PDF facts.
No inferred eligibility, API zero rent, or cross-option money joins.
"""
import re
from collections import defaultdict
from notice_linkage import date_value
from notice_query import _price_filters, _region_filters
from notice_retrieval import allowed_hit, CHUNK_VERSION
from notice_registry import _pdf_money_interval_manwon
from pdf_notice_search import regional_money_screen

_TARGETS = {
    "신혼": r"신혼(?:부부)?|예비\s*신혼",
    "신생아": r"신생아",
    "청년": r"청년",
    "대학생": r"대학생",
    "고령자": r"고령자|노인",
    "다자녀": r"다자녀",
    "한부모": r"한\s*부모",
    "장애인": r"장애인|주거약자",
    "수급자": r"수급자",
}
_TYPES = {"행복주택":r"행복주택","국민임대":r"국민임대","영구임대":r"영구임대",
          "전세임대":r"전세임대","매입임대":r"매입임대","장기전세":r"장기전세",
          "통합공공임대":r"통합공공임대","50년 공공임대":r"50\s*년\s*공공임대",
          "기숙사형":r"기숙사형"}
_MONEY_ALIASES = {"rentGtn":{"deposit","security_deposit","rentGtn","보증금","임대보증금"},
                  "mtRntchrg":{"monthly_rent","monthly_rental_fee","mtRntchrg","월세","월임대료","월 임대료"}}
_RULE_FIELDS = {"interest_rate","rental_rate","rent_rate_range","deposit_rate","deposit_rent_rate",
                "rental_condition","renewal_rent_calculation","renewal_rent_calculation_method"}
_TARGET_FIELDS = {"target","target_group","target_audience","application_category","eligibility",
                  "application_eligibility","application_requirement","eligibility_criteria","priority_category",
                  "eligibility_requirement","eligibility_condition","eligibility_scope",
                  "eligibility_inclusion","household_requirement","marital_requirement","notice_name"}
def _s(x):
    return str(x if x is not None else "").strip()
def _unique(values):
    return list(dict.fromkeys(v for v in values if v))
def _joined(values, max_items=3):
    items=_unique(values)
    return " / ".join(items[:max_items]) + (f" 외 {len(items)-max_items}건" if len(items)>max_items else "")
def _fact_text(f):
    return " | ".join(_s(f.get(k)) for k in ("raw_value","subject","condition_text","option_label") if _s(f.get(k)))
def _source(f):
    return f"{f.get('source_page')}쪽 · {_s(f.get('sha256'))[:8]}"
def authorized_facts(scope, facts):
    if not scope:
        return []
    out=[]
    for f in facts:
        sha=f.get("sha256"); page=f.get("source_page"); oid=f.get("option_id")
        if not sha or not isinstance(page,int) or page<1 or f.get("confidence_status")!="explicit" or not _s(f.get("raw_value")):
            continue
        subject=_s(f.get("subject") or (f.get("fact") or {}).get("subject"))
        common=bool(not oid and re.fullmatch(r"공고\s*(?:전체|공통)|전체\s*공통|공통\s*적용|모든\s*(?:신청자|주택|선택지)\s*(?:공통|적용)",subject))
        meta=dict(document_id="sha256:"+sha,page_number=page,option_id=oid or "",
                  evidence_scope="option" if oid else "common" if common else "unknown",chunk_version=CHUNK_VERSION)
        if allowed_hit(meta,scope["document_ids"],scope.get("document_rules",{})):
            out.append(f)
    return out

def _title_groups(name):
    return [k for k,p in _TARGETS.items() if re.search(p,name)]
def _type_text(item):
    return _joined(_s(r.get("suplyTyNm")) for r in item["rows"]) or "미확인"
def _period(item):
    pairs=[]
    for r in item["rows"]:
        a,b=date_value(r.get("beginDe")),date_value(r.get("endDe"))
        if a and b: pairs.append(f"{a} ~ {b}")
    return _joined(pairs) or "미확인"
def _fact_display(f):
    raw=_s(f.get("raw_value")); unit=_s(f.get("unit_text"))
    if unit and not raw.endswith(unit): raw+=" "+unit
    extras=_joined([_s(f.get("subject")), _s(f.get("condition_text"))],2)
    return raw+(f" ({extras})" if extras else "")+f" [{_source(f)}]"
def catalogue_rows(catalog, scopes, facts_by_pid):
    output=[]
    for pid,item in catalog.items():
        facts=authorized_facts(scopes.get(pid),facts_by_pid.get(pid,[]))
        title_groups=_title_groups(item["display_name"])
        pdf_targets=[_fact_display(f) for f in facts if f.get("field_name") in {"target","target_group","target_audience","application_category"}]
        pdf_types=[_fact_display(f) for f in facts if f.get("field_name")=="supply_type"]
        dates=[_fact_display(f) for f in facts if f.get("field_name") in {"application_period","application_start","application_end"}]
        output.append({"공고명":item["display_name"],"공고 ID":pid,
            "지역":_joined(_s(r.get("signguNm")) or _s(r.get("brtcNm")) for r in item["rows"]) or "미확인",
            "공급 유형":_type_text(item)+(f" | PDF 추출: {_joined(pdf_types,1)}" if pdf_types else " (API)"),
            "모집 대상":(" · ".join(title_groups)+" (공고명)" if title_groups else "공고명에 대상 미표기")+
                         (f" | PDF 추출: {_joined(pdf_targets,2)}" if pdf_targets else ""),
            "접수 기간":_period(item)+" (API)"+(f" | PDF 추출: {_joined(dates,2)}" if dates else ""),
            "PDF":"현재본 검색 범위 확인" if pid in scopes else "제한 범위 확인 필요"})
    return output

def _money_bounds(question):
    limits=_price_filters(question)
    return {f:(limits.get("min_"+k+"_manwon"),limits.get("max_"+k+"_manwon"))
            for f,k in (("rentGtn","deposit"),("mtRntchrg","monthly_rent"))
            if "min_"+k+"_manwon" in limits or "max_"+k+"_manwon" in limits}
def _safe_interval(f):
    value=_s(f.get("raw_value")); unit=_s(f.get("unit_text"))
    # No rates, formulas, conditional/conversion examples or ambiguous amounts.
    if re.search(r"%|연\s*이율|할증|전환|예시|산식|산정|별도|지원한도|최대|최소|이하|이상|미만|초과",_fact_text(f)):
        return None
    if not value or not (re.search(r"[원만억]",value) or unit in ("원","천원","만원","억원")):
        return None
    # The legacy converter does not parse numeric thousand-won units reliably.
    if (unit=="천원" or value.endswith("천원")) and re.fullmatch(r"[\d,.]+(?:\s*천원)?",value):
        try:
            a=float(value.removesuffix("천원").strip().replace(",",""))/10
            return (a,a)
        except ValueError:
            return None
    return _pdf_money_interval_manwon(value,unit)
def _within(interval,bounds):
    lo,hi=bounds
    return (lo is None or interval[0]>=lo) and (hi is None or interval[1]<=hi)
def _money_rows(pid,item,facts,required,verified,category_hit):
    base={"공고 ID":pid,"공고명":item["display_name"],"모집 대상":" · ".join(_title_groups(item["display_name"])) or "상세 확인",
          "공급 유형":_type_text(item),"접수 기간":_period(item)}
    result=[]
    # Retain existing stricter canonical evidence only for pure price queries.
    if not category_hit:
        for row in verified:
            if row["공고 ID"]==pid and row["상태"].startswith("PDF 금액 조건 일치"):
                result.append(dict(base,**row,**{"출처":"검증된 PDF 선택지 · 표시 쪽 참조"}))
        if result:
            return result
    groups=defaultdict(dict)
    rules=[]
    for f in facts:
        name=f.get("field_name")
        if name in _RULE_FIELDS and "mtRntchrg" in required:
            rules.append(f)
        for field,aliases in _MONEY_ALIASES.items():
            if name not in aliases or field not in required:
                continue
            # Only same document, same explicit option AND same condition can combine.
            # When option ID is missing, keep separate facts; do not manufacture a pair.
            key=(f["sha256"],f.get("option_id") or ("single",f.get("fact_id") or id(f)),
                 _s(f.get("subject")),_s(f.get("condition_text")))
            groups[key].setdefault(field,[]).append(f)
    for key,values in groups.items():
        entries=[f for ff in values.values() for f in ff]
        amount=" / ".join(("보증금" if field=="rentGtn" else "월 임대료")+": "+_fact_display(f) for field,ff in values.items() for f in ff)
        intervals={field:_safe_interval(ff[0]) for field,ff in values.items() if len(ff)==1}
        complete=all(field in intervals and intervals[field] is not None for field in required)
        if complete:
            ok=all(_within(intervals[field],bounds) for field,bounds in required.items())
            status="PDF 추출금액 범위 일치 후보 · 원문 확인 필요" if ok else "PDF 추출금액 기준 범위 전체 일치 아님"
        else:
            status="금액 산정식/조건 또는 동일 선택지 근거 확인 필요"
        if category_hit:
            status+=" · 대상/금액 동일 적용 여부 확인"
        result.append(dict(base,**{"선택지":_s(entries[0].get("option_label") or entries[0].get("subject")) or "대상 미확인",
                                      "금액 조건":amount,"출처":"PDF 추출 · "+_joined(_source(f) for f in entries),
                                      "상태":status}))
    if rules:
        result.append(dict(base,**{"선택지":"산정 기준","금액 조건":_joined((_fact_display(f) for f in rules),4),
                                   "출처":"PDF 추출 · "+_joined(_source(f) for f in rules),"상태":"고정 금액으로 판정할 수 없음"}))
    if not result:
        result.append(dict(base,**{"선택지":"미확인","금액 조건":"저장된 PDF에서 비교 근거 미확인 (0원으로 처리하지 않음)",
                                   "출처":"원문 추가 확인 필요","상태":"금액 근거 미확인"}))
    return result

def regional_search(question,catalog,scopes,facts_by_pid,offers,region=None,district=None):
    if re.search(r"제외|말고|빼고|아니면|또는|혹은|이거나",question):
        raise ValueError("제외·OR 조건은 지원하지 않습니다. 한 가지 조건 조합으로 검색해 주세요.")
    if region:
        filters=_region_filters(question,region)
        district_filter=filters.get("signguNm")
        if district_filter and (not district or district=="전체" or district_filter!=district):
            raise ValueError("질문의 시군구를 지도에서 선택하고 다시 검색해 주세요.")
    targets=[k for k,p in _TARGETS.items() if re.search(p,question)]
    types=[k for k,p in _TYPES.items() if re.search(p,question)]
    required=_money_bounds(question)
    if not (targets or types or required):
        return [],[],False
    if len(types)>1:
        raise ValueError("공급 유형은 한 번에 하나씩 검색해 주세요.")
    verified=regional_money_screen(question,catalog,{k:v for k,v in scopes.items() if not v.get("body_only")},offers)[0] if required else []
    matched=[]; other=[]
    for pid,item in catalog.items():
        name=item["display_name"]
        facts=authorized_facts(scopes.get(pid),facts_by_pid.get(pid,[]))
        title_ok=all(re.search(_TARGETS[k],name) for k in targets)
        type_ok=all(re.search(_TYPES[k],name+" "+_type_text(item)) for k in types)
        related=[f for f in facts if (f.get("field_name") in _TARGET_FIELDS or _s(f.get("field_name")).startswith("eligibility_"))
                 and all(re.search(_TARGETS[k],_fact_text(f)) for k in targets)]
        target_ok=title_ok or bool(related)
        # 모집 분야가 분명히 다른 전용 공고만 목록에서 제외한다.
        # 대학생·한부모 등 세부 자격이나 복수 대상은 제목만으로 배제하지 않는다.
        if not target_ok and not related:
            families = ({"청년"}, {"신혼", "신생아"}, {"고령자"}, {"다자녀"})
            known = set(_title_groups(name))
            for f in facts:
                if f.get("field_name") in {"target", "target_group", "target_audience", "application_category"}:
                    known.update(_title_groups(_fact_text(f)))
            if (re.search(r"청년|신혼|신생아|고령자|다자녀", name)
                    and re.search(r"(?:매입|전세)\s*임대", name)
                    and "행복주택" not in name
                    and any(known and known <= family and family.isdisjoint(targets)
                            and set(targets) <= set.union(*families) for family in families)):
                continue
        if not(type_ok and target_ok):
            other.append({"공고 ID":pid,"공고명":name,"상태":"요청 대상·유형 근거 미확인 (신청 불가를 의미하지 않음)"})
            continue
        if required:
            matched.extend(_money_rows(pid,item,facts,required,verified,bool(targets or types)))
        else:
            matched.append({"공고 ID":pid,"공고명":name,"모집 대상":" · ".join(_title_groups(name)) or (" · ".join(targets)+" (PDF 관련 표현)" if related and targets else "상세 확인"),
                "공급 유형":_type_text(item),"접수 기간 (API)":_period(item),
                "근거":("공고명 / API 공급 유형" if title_ok else "PDF 대상 관련 추출값: "+_joined((_fact_display(f) for f in related),2)),
                "상태":"공고명·유형 일치 후보 · 신청 자격 별도 확인" if title_ok else "PDF 관련 대상 후보 · 신청 자격 별도 확인"})
    if required:
        def priority(row):
            status=row["상태"]
            return (0 if status.startswith("PDF 금액 조건 일치") else
                    1 if status.startswith("PDF 추출금액 범위 일치 후보") else
                    3 if "전체 일치 아님" in status else 2)
        matched.sort(key=priority)
    return matched,other,True
