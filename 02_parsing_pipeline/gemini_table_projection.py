"""Gemini가 이미 분석한 표의 기본 임대조건만 원문 숫자 행과 대조하여 보완한다.

원본 파싱 캐시를 변경하지 않는다. 머리글/단위/원문 위치가 불명확한 표는
기존 options를 그대로 보존하며, 추측으로 행이나 월세를 만들지 않는다.
"""
from __future__ import annotations
import copy
import hashlib
import re
from pathlib import Path

def _compact(value):
    return re.sub(r"\s+", "", str(value or ""))

def _number(value):
    value = str(value or "").strip()
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)", value):
        return None
    return int(value.replace(",", ""))

def _one(headers, predicate):
    found = [i for i, h in enumerate(headers) if predicate(h)]
    return found[0] if len(found) == 1 else None

def _unit(header):
    m = re.findall(r"\((원|천원|만원)\)", header)
    return m[0] if len(set(m)) == 1 else None

def _rects(page, value):
    # 단독 숫자 토큰만 사용하여 111,900을 1,111,900에서 인식하지 않는다.
    expected = _number(value)
    if expected is None:
        return []
    return [w[:4] for w in page.get_text("words") if _number(w[4]) == expected]

def _same_row(page, values):
    """원본 PDF에서 같은 높이, 원문 열 순서로 숫자들이 존재해야 한다."""
    matches = [_rects(page, value) for value in values]
    if not all(matches):
        return False
    for first in matches[0]:
        cy = (first[1] + first[3]) / 2
        x = first[2]
        ok = True
        for options in matches[1:]:
            candidates = [r for r in options if abs((r[1]+r[3])/2-cy) <= 2.5 and r[0] >= x-0.5]
            if not candidates:
                ok = False
                break
            x = min(candidates, key=lambda r:r[0])[2]
        if ok:
            return True
    return False

def _fact(key, value, unit=None):
    return {"field_name":key,"value":str(value),"unit":unit,"condition":None,
            "subject":None,"confidence_status":"explicit"}

def _site(element, page_text):
    content = str(element.get("content") or "")
    facts = element.get("facts") or []
    names = {str(f.get("value")) for f in facts if f.get("field_name")=="complex_name"
             and f.get("confidence_status")=="explicit" and not f.get("condition") and f.get("value")}
    if len(names) == 1:
        name = next(iter(names))
    else:
        # 명시적인 단지 제목: 주소 형식만 사용한다.
        m = re.search(r"(?:^|\n)\s*[■▪●]?\s*([^:\n]+?)\s*:\s*(?:서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|충청|경상|전라|전북|전남|제주)",content)
        name = m.group(1).strip() if m else ""
        name = re.sub(r"\s*(?:행복주택|국민임대주택|영구임대주택)$","",name)
    return name if name and _compact(name) in page_text else ""

def _basic_options(element, page, site, deposit_only):
    headers = [_compact(x) for x in (element.get("column_paths") or element.get("columns") or [])]
    if not headers:
        return []
    basic = lambda h: not re.search(r"전환|최대|최소|증액|감액|할인|변경",h)
    dep = _one(headers,lambda h: basic(h) and "임대보증금" in h and
               ("계" == h.split(">")[-1] or bool(re.fullmatch(r"임대보증금\((원|천원|만원)\)",h))))
    rent = _one(headers,lambda h: basic(h) and ("월임대료" in h or "월세" in h))
    down = _one(headers,lambda h: basic(h) and "임대보증금" in h and h.endswith(">계약금"))
    rest = _one(headers,lambda h: basic(h) and "임대보증금" in h and h.endswith(">잔금"))
    size = _one(headers,lambda h: h in {"공급형별","공급형","주택형","형별","공급형(㎡)"})
    group = _one(headers,lambda h: h in {"공급대상","입주대상","대상","신청대상"})
    complex_col = _one(headers,lambda h: h in {"단지","단지명","주택단지","주택단지명"})
    if dep is None or size is None or not _unit(headers[dep]):
        return []
    # 월세 없음은 단순 누락이 아니라 원문이 보증금만 명시한 경우에 한함.
    if rent is None and (not deposit_only or any("월임대료" in h or "월세" in h for h in headers)):
        return []
    if rent is not None and not _unit(headers[rent]):
        return []
    out = {}
    for row in element.get("rows") or []:
        cells = row.get("cells") or []
        if len(cells) != len(headers):
            continue
        d = _number(cells[dep]); r = _number(cells[rent]) if rent is not None else 0
        if d is None or r is None or d <= 0:
            continue
        indices = [dep]
        if down is not None and rest is not None:
            a,b = _number(cells[down]),_number(cells[rest])
            if a is None or b is None or a+b != d or not (_unit(headers[down]) == _unit(headers[rest]) == _unit(headers[dep])):
                continue
            indices += [down,rest]
        if rent is not None:
            indices.append(rent)
        if len(indices) < 2 or not _same_row(page,[cells[i] for i in sorted(indices)]):
            continue
        size_value = str(cells[size] or "").strip()
        target = str(cells[group] or "").strip() if group is not None else ""
        complex_name = str(cells[complex_col] or "").strip() if complex_col is not None else site
        if not size_value or not complex_name or (group is not None and not target):
            continue
        # 단지 명칭도 원문에서 확인한다. 괄호 안 블록명은 공백/줄바꿈을 허용.
        if _compact(complex_name) not in _compact(page.get_text()):
            continue
        label = " · ".join(v for v in (complex_name,size_value,target) if v)
        facts = [_fact("complex_name",complex_name),_fact("supply_size",size_value),
                 _fact("deposit",str(d),_unit(headers[dep])),
                 _fact("monthly_rent",str(r),_unit(headers[rent]) if rent is not None else "원")]
        if target:
            facts.append(_fact("target_group",target))
        row_evidence = " | ".join(f"{headers[i]}: {cells[i]}" for i in sorted(indices))
        for f in facts:
            if f["field_name"] in {"deposit","monthly_rent"}:
                f["evidence_quote"] = row_evidence if rent is not None or f["field_name"] == "deposit" else "원문: 임대조건은 임대보증금으로만 구성"
        key = (complex_name,size_value,target,d,r)
        if key in out:
            # 동일 기본 금액의 여러 하위 주택 타입/전환 행은 하나의 검색 조건으로
            # 표시하되 Gemini가 추출한 원본 셀은 보존한다.
            out[key]["table_rows"].append(list(cells))
            continue
        out[key] = {"label":label,"applicability_text":label,
                    "table_rows":[list(cells)],
                    "api_row_index":None,"mapping_evidence":None,"facts":facts,
                    "projection":"gemini_cached_table_checked_v1"}
    return list(out.values())

def project_cached_gemini_tables(pages, pdf_path, digest):
    """원본 PDF/캐시가 모두 있을 때만 보완. 기존 Gemini 요청·캐시 키에는 영향 없음."""
    path = Path(pdf_path)
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
        return pages,0
    try:
        import pymupdf
        doc = pymupdf.open(path)
    except Exception:
        return pages,0
    copy_pages=copy.deepcopy(pages)
    count=0
    with doc:
        for parsed in copy_pages:
            pn=int(parsed.get("page_number") or 0)
            if not 1<=pn<=len(doc):
                continue
            page=doc[pn-1]
            page_text=_compact(page.get_text())
            deposit_only=bool(re.search(r"임대조건은임대보증금으로만구성",page_text))
            site=""
            for e in parsed.get("elements") or []:
                # 바로 앞의 명시적 단지 제목만 허용. 다른 표/단지로 넘어가면 초기화.
                named=_site(e,page_text)
                if named:
                    site=named
                if e.get("type")!="table":
                    if not named:
                        site=""
                    continue
                derived=_basic_options(e,page,site,deposit_only)
                site=""
                if not derived:
                    continue
                originals=e.get("options") or []
                # 기존 선택지가 완전 동일한 기본 금액을 갖는 경우 원래 근거도 보존한다.
                def money_key(o):
                    from notice_field_search import _norm
                    result=[]
                    for key,alias in (("rentGtn","deposit"),("mtRntchrg","monthly_rent")):
                        vals={_norm(key,f.get("value"),f.get("unit")) for f in o.get("facts",[])
                              if f.get("field_name")==alias and f.get("confidence_status")=="explicit"
                              and not f.get("condition")}
                        result.append(next(iter(vals)) if len(vals)==1 else None)
                    return tuple(result)
                original_keys=[money_key(o) for o in originals]
                derived_keys=[money_key(o) for o in derived]
                # 이전 구조화가 가진 조건과 상충하거나 복수 금액 후보라면 덮어쓰지 않는다.
                if any(None in key or derived_keys.count(key)!=1 or original_keys.count(key)!=1
                       for key in original_keys):
                    continue
                def label_core(text):
                    return re.sub(r"[\s·형_-]+","",str(text or ""))
                if any(label_core(o.get("label")) not in label_core(derived[derived_keys.index(k)]["label"])
                       for o,k in zip(originals,original_keys) if o.get("label")):
                    continue
                if any(f.get("condition") for o in originals for f in o.get("facts",[])
                       if f.get("field_name") in {"deposit","monthly_rent"}):
                    continue
                for o in derived:
                    key=money_key(o)
                    if key in original_keys:
                        original=originals[original_keys.index(key)]
                        # 기존 조건·대상 등 금액 외 사실을 손실시키지 않습니다.
                        existing={f.get("field_name") for f in o["facts"]}
                        for f in original.get("facts",[]):
                            if f.get("field_name") not in existing:
                                o["facts"].append(copy.deepcopy(f))
                        o["previous_gemini_option"] = copy.deepcopy(original)
                e["options"]=derived
                count+=len(derived)
    return copy_pages,count
