"""I-C 운영 적용: 날짜는 보조 근거, 공고 출처/본문과 공급조건의 검증은 분리."""
import datetime as dt
import difflib, re, unicodedata
from collections import defaultdict
from urllib.parse import urlsplit, parse_qsl
def norm(s):
    s = unicodedata.normalize('NFKC', str(s or '')).lower()
    return re.sub(r'[^a-z0-9가-힣]', '', s)


def title(s):
    s = unicodedata.normalize('NFKC', str(s or '')).lower()
    s = re.sub(r'\.pdf$', '', s)
    s = re.sub(r'(?<!\d)20\d{2}(?:\s*년|(?=\s))|\b(?:20)?\d{2}[.\-/]\d{1,2}[.\-/]\d{1,2}\.?|(?<!\d)20\d{6}(?!\d)|(?<!\d)\d{6}(?!\d)', '', s)
    s = re.sub(r'정정공고|수정공고|공고문|공고|최종|수정|입주자|예비|모집|주택|지역본부|붙임\d*', '', s)
    return norm(s)


def date_value(s, year=None):
    s = str(s or '').strip()
    m = re.match(r'^(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})(?!\d)', s)
    if not m:
        m = re.match(r'^(20\d{2})(\d{2})(\d{2})(?!\d)', s)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.match(r'^(\d{1,2})\s*[.\-/월]\s*(\d{1,2})(?!\d)', s)
        if not m or not year: return None
        y = year; mo, d = map(int, m.groups())
    try: return dt.date(y, mo, d).isoformat()
    except ValueError: return None


def dates(facts):
    # 연도가 명시된 공고일만 사용하여 월/일을 복원. 연말/연초 추정은 하지 않음.
    years = {int(d[:4]) for f in facts if f['source_page'] == 1 and f['field_name'] == 'announcement_date'
             if (d := date_value(f['raw_value']))}
    year = next(iter(years)) if len(years) == 1 else None
    groups = defaultdict(lambda: defaultdict(set))
    for f in facts:
        key = f['field_name']; context = str(f['subject'] or '') + ' ' + str(f['condition_text'] or '')
        if key not in ('application_start','application_end'): continue
        if re.search('서류|계약|발표|제출|당첨|입주일|등기우편', context): continue
        val = date_value(f['raw_value'], year)
        if val: groups[(f['source_page'], norm(context))][key].add(val)
    return {(next(iter(v['application_start'])),next(iter(v['application_end']))) for v in groups.values()
            if len(v['application_start']) == len(v['application_end']) == 1
            and next(iter(v['application_start'])) <= next(iter(v['application_end']))}


def similarity(a,b):
    a,b=title(a),title(b)
    if not a or not b: return 0.0
    # 전세임대 I/II 같이 핵심 구분자가 다른 경우 벌점
    aa=re.search(r'전세임대(ii|i|2|1)(?![a-z0-9])',a); bb=re.search(r'전세임대(ii|i|2|1)(?![a-z0-9])',b)
    grade={'i':1,'1':1,'ii':2,'2':2}
    if aa and bb and grade[aa.group(1)] != grade[bb.group(1)]: return 0.0
    return difflib.SequenceMatcher(None,a,b,autojunk=False).ratio()



BODY_FACTS = {"application_method","required_documents","required_document","income_requirement",
              "eligibility_criteria","eligibility_requirement","application_start","application_end",
              "age_requirement","asset_limit","selection_procedure","application_procedure",
              "application_eligibility","income_limit"}

def source_key(value):
    try:
        u = urlsplit(str(value or "").strip())
        if u.scheme not in ("http","https") or not u.hostname:
            return None
        return (u.scheme, u.hostname.casefold(), u.port, u.path.rstrip("/"), tuple(sorted(parse_qsl(u.query,keep_blank_values=True))))
    except ValueError:
        return None

def title_grade(value):
    raw = unicodedata.normalize("NFKC",str(value or "")).casefold()
    m = re.search(r"전세\s*임대\s*(ii|i|2|1)(?![a-z0-9])",raw)
    return {"i":1,"1":1,"ii":2,"2":2}.get(m.group(1)) if m else None

def linkage_evidence(pid, records, mapping, facts, current_ids, all_ids):
    """Never use date/score alone to change ownership. No historical or ambiguous link."""
    if (mapping.get("current_status") != "current" or mapping.get("link_status") not in {"confirmed","shared_source"}
            or mapping.get("role") not in {"main_notice","correction_notice"} or set(current_ids) != {pid}):
        return None
    ev = mapping.get("evidence") or {}
    urls = {source_key(r.get("url")) for r in records} - {None}
    sources = [ev.get("source_page")] + [x.get("source_page") for x in (ev.get("source_observations") or []) if isinstance(x,dict)]
    if not any(source_key(u) in urls for u in sources if u):
        return None
    if ev.get("current_status") not in (None,"current"):
        return None
    names = [f["raw_value"] for f in facts if f["field_name"]=="notice_name" and f["source_page"]<=2]
    parsed_names = names[:]
    names = names + [mapping.get("file_name")]
    titles = [r.get("pblancNm") for r in records]
    # 명시된 I/II 차이 및 다른 MyHome ID는 점수로 덮지 않습니다.
    if any(title_grade(a) and title_grade(b) and title_grade(a)!=title_grade(b) for a in titles for b in names):
        return None
    for f in facts:
        if f["field_name"]=="pblanc_id" and f["source_page"]<=2:
            v=str(f["raw_value"] or "").strip()
            if v != pid and (v in all_ids or (re.fullmatch(r"\d{1,8}",v) and not date_value(v))):
                return None
    sim=max((similarity(a,b) for a in titles for b in names),default=0)
    if parsed_names and max((similarity(a,b) for a in titles for b in parsed_names),default=0)<.65:
        return None
    pair_set=dates(facts)
    api_pairs={(date_value(r.get("beginDe")),date_value(r.get("endDe"))) for r in records}
    hit=bool(pair_set & api_pairs)
    # 날짜가 동일해도 제목 하한과 공식 출처가 필수. 일정 불일치는 진단으로만 표시.
    if sim<.75 or (mapping["link_status"]=="shared_source" and not (hit or sim>=.90)):
        return None
    places={norm(f["raw_value"]) for f in facts if f["field_name"] in ("complex_name","address")
            and f["source_page"]<=5 and norm(f["raw_value"])}
    place_hit=any(norm(r.get("hsmpNm")) in places or norm(r.get("fullAdres")) in places for r in records)
    return {"title_similarity":round(sim,3),"date_pair_match":hit,
            "date_pair_count":len(pair_set),"place_match":place_hit,
            "score":round(30*hit+25*sim+15*place_hit,2),
            "date_status":"일치" if hit else ("별도 확인" if pair_set else "추출 없음")}

def body_filters_supported(filters):
    """본문 단독 후보는 공급조건을 증명하지 않으므로 광역시도 검색에만 추가."""
    return bool(filters.get("brtcNm")) and not any(
        filters.get(k) not in (None,"",False) for k in
        ("signguNm","houseTyNm","suplyTyNm","date_start","date_end","deadline_to","open_only")
    ) and not any(filters.get(k) is not None for k in
        ("min_deposit_manwon","max_deposit_manwon","min_monthly_rent_manwon","max_monthly_rent_manwon"))
