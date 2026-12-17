"""질문에서 지역과 검색 조건을 해석합니다. 지역 코드는 같은 폴더의 JSON을 참조합니다."""
from __future__ import annotations
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from notice_money import amount_won
from functools import lru_cache
from pathlib import Path
from notice_field_search import evaluate_search_offer, region_key
KST = timezone(timedelta(hours=9))
FIELD_LABELS = {
    "brtcNm": "시도",
    "signguNm": "시군구",
    "houseTyNm": "주택 유형",
    "rentGtn": "보증금",
    "mtRntchrg": "월 임대료",
    "beginDe": "접수 시작",
    "endDe": "접수 마감",
}
MONEY = {"deposit": "rentGtn", "monthly_rent": "mtRntchrg"}
DETAIL = re.compile(
    r"자격|소득|자산|서류|가점|선정|우선순위|예외|거주요건|무주택|나이|대상|문의처|"
    r"계약|대리신청|오프라인|온라인|방문|현장|인터넷|신청처|접수처|"
    r"(?:신청|접수|청약|제출)(?:하는)?(?:방법|절차|과정|장소|경로|순서|조건)|"
    r"어떻게|어디서|어디에서|필요한|비교|차이|면적|평형|공급유형|공급호수|공고일|주소|전환|관리비"
)
OPEN = re.compile(r"(?:접수|모집|신청)중|(?:지금|오늘|현재)신청(?:이)?가능한|신청할수있는")
ALIASES = {
    "서울": "서울특별시",
    "부산": "부산광역시",
    "인천": "인천광역시",
    "대전": "대전광역시",
    "대구": "대구광역시",
    "울산": "울산광역시",
    "세종": "세종특별자치시",
    "경기": "경기도",
    "충북": "충청북도",
    "충남": "충청남도",
    "경북": "경상북도",
    "경남": "경상남도",
    "전북": "전북특별자치도",
    "강원": "강원특별자치도",
    "제주": "제주특별자치도",
    "전남광주": "전남광주통합특별시",
    "강원도": "강원특별자치도",
    "전라북도": "전북특별자치도",
}
@dataclass
class QueryPlan:
    filters: dict = field(default_factory=dict)
    fields: tuple = ()
    open_only: bool = False
    route: str = "structured"

# 공백을 정리해 질문 비교 준비
def _compact(text):
    return re.sub(r"\s+", "", str(text or ""))

# 질문이 요구한 필드 추출
def requested_fields(question):
    text = _compact(question)
    patterns = {
        "brtcNm": "지역|시도",
        "signguNm": "지역|시군구",
        "houseTyNm": "주택유형",
        "rentGtn": "보증금",
        "mtRntchrg": "월세|임대료",
        "beginDe": "시작일|개시일|접수시작|모집시작",
        "endDe": "종료일|마감",
    }
    result = [k for k, pattern in patterns.items() if re.search(pattern, text)]
    if OPEN.search(text) or re.search(
        r"(?:모집|접수|신청)(?:기간|일정|일자|언제)|언제부터|언제까지", text
    ):
        result.extend(("beginDe", "endDe"))
    return tuple(dict.fromkeys(result))

# 질문의 검색 유형 선택
def question_route(question):
    text = _compact(question)
    if DETAIL.search(text):
        return "rag"
    if requested_fields(text) or re.search(
        r"목록|리스트|찾아|공고명|나열|공고.*(?:있|보여|알려)", text
    ):
        return "structured"
    return "rag"

# 지역 코드 파일 읽기
@lru_cache(maxsize=1)
def _places():
    rows = json.loads(Path(__file__).with_name("region_codes.json").read_text(encoding="utf-8"))
    provinces = dict(ALIASES)
    districts = defaultdict(set)
    for row in rows:
        province = row["광역시도"]
        provinces[province] = province
        if province.endswith("시") and province[:2] in ALIASES:
            provinces[province[:2] + "시"] = province
        district = row["시군구"]
        if district == province:
            continue
        # 수원시와 영통구처럼 시와 구 이름을 함께 처리합니다.
        for name in {district, *district.split()}:
            districts[_compact(name)].add((province, name))
    # 제주시는 제주특별자치도 안의 시로 구분합니다.
    provinces.pop("제주시", None)
    # 남양주시와 양주시가 겹치면 긴 이름을 먼저 선택합니다.
    names = set(provinces) | set(districts) | {"광주", "광주광역시", "전남", "전라남도"}
    pattern = re.compile("|".join(re.escape(x) for x in sorted(names, key=lambda x: (-len(x), x))))
    return provinces, districts, pattern

# 질문 속 지역 조건 추출
def _region_filters(question, selected_region):
    provinces, districts, pattern = _places()
    names = pattern.findall(_compact(question))
    if any(n in {"광주", "광주광역시", "전남", "전라남도"} for n in names):
        raise ValueError(
            "광주·전남은 지도에서 시도를 선택하고 정확한 시군구를 지정해 주세요. 경기 광주시는 ‘경기 광주시’로 입력하세요."
        )
    regions = {provinces[n] for n in names if n in provinces}
    if len(regions) > 1:
        raise ValueError("시도를 하나만 지정해 주세요. 여러 지역을 동시에 검색할 수 없습니다.")
    region = next(iter(regions), None)
    if selected_region and region and region_key(selected_region) != region_key(region):
        raise ValueError(f"선택한 시도({selected_region})와 질문의 시도({region})가 다릅니다.")
    result = {"brtcNm": region} if region else {}
    matches = {n for n in names if n in districts}
    if len(matches) > 1:
        raise ValueError("질문에 시군구가 여러 개 있습니다. 한 곳씩 검색해 주세요.")
    if matches:
        key = next(iter(matches))
        options = districts[key]
        if region or selected_region:
            options = {
                (p, d) for p, d in options if region_key(p) == region_key(region or selected_region)
            }
        if len(options) != 1:
            raise ValueError(
                f"‘{key}’의 시도를 확인해 주세요. 선택한 시도와 다르거나 같은 이름이 여러 지역에 있습니다."
            )
        result["brtcNm"], result["signguNm"] = next(iter(options))
    return result
_AMOUNT = r"\d[\d천백십억만]*(?:[,.]\d+[\d천백십억만]*)*원?"
_PRICE = re.compile(
    rf"(?P<kind>보증금|월임대료|월세|임대료)(?:은|는|이|가|:)?(?P<prefix>최대|최소)?"
    rf"(?P<first>{_AMOUNT})(?:(?:[~∼～–-]|부터)(?P<last>{_AMOUNT})(?:까지)?"
    rf"|(?P<limit>이하|이상|미만|초과|까지|이내|미만으로|보다적은|보다많은))?"
)
_MORE = re.compile(
    rf"(?:이고|이며|이고,|,|에|으로|인)?(?P<amount>{_AMOUNT})(?P<limit>이상|이하|미만|초과)"
)

# 보증금과 월세 범위 추출
def _price_filters(question):
    text = _compact(question)
    bounds = {}

    # 해석한 가격 조건 추가
    def add(kind, raw, op):
        won = amount_won(raw)
        if op in ("이상", "초과", "최소", "보다많은", None):
            key = f"min_{kind}_manwon"
            bounds[key] = max(bounds.get(key, 0), won + int(op in ("초과", "보다많은")))
        if op not in ("이상", "초과", "최소", "보다많은"):
            key = f"max_{kind}_manwon"
            high = won - int(op in ("미만", "보다적은"))
            bounds[key] = min(bounds.get(key, high), high)
    remaining = []
    pos = 0
    for m in _PRICE.finditer(text):
        remaining.append(text[pos : m.start()])
        pos = m.end()
        kind = "deposit" if m["kind"] == "보증금" else "monthly_rent"
        first, last = m["first"], m["last"]
        if last:
            if not re.search("[억만원]", first):
                unit = re.fullmatch(r"[\d,.]+([천백십]?[억만]원?|[천백십]?원)", last)
                if not unit:
                    raise ValueError("금액 범위의 양쪽에 단위를 입력해 주세요.")
                first += unit[1]
            add(kind, first, "이상")
            add(kind, last, "이하")
        else:
            add(kind, first, m["limit"] or m["prefix"])
            extra = _MORE.match(text, pos)
            if extra and m["limit"]:
                add(kind, extra["amount"], extra["limit"])
                pos = extra.end()
        if re.match(r"대|내외|정도|전후|[~∼～–-]|부터|보다|미만|초과", text[pos:]):
            raise ValueError("금액은 정확한 상한·하한이나 범위로 적어 주세요.")
    remaining.append(text[pos:])
    residual = "".join(remaining)
    if (
        re.search(r"(?:보증금|월세|임대료).{0,5}\d", residual)
        or re.search(r"\d[\d,.천백십억만]*원?(?:이하|이상|미만|초과|이내)", residual)
        or (bounds and re.search("또는|혹은|아니면|이거나|제외|말고|말아|빼고", text))
    ):
        raise ValueError(
            "해석하기 어려운 조건입니다. 보증금과 월세를 각각 단위와 함께 적고, 한 번에 한 조건 조합만 지정해 주세요."
        )
    return {k: won / 10_000 for k, won in bounds.items()}

# 자연어 질문을 검색 조건으로 변환
def parse_question(question, selected_region=None, selected_district=None):
    if not _compact(question):
        return QueryPlan()
    text = _compact(question)
    filters = _region_filters(question, selected_region)
    filters.update(_price_filters(question))
    deadline = re.findall(r"(\d{4})[년./-](\d{1,2})[월./-](\d{1,2})일?(?:까지|이전|이내)", text)
    if deadline:
        if len(deadline) != 1 or "마감" not in text or "이전" in text or "이내" in text:
            raise ValueError("마감일 상한은 ‘2026년 12월 16일까지 마감’ 형식으로 적어 주세요.")
        try:
            filters["deadline_to"] = date(*map(int, deadline[0])).isoformat()
        except ValueError:
            raise ValueError("유효한 마감 날짜를 적어 주세요.") from None
    elif re.search(r"\d+월\d+일|\d{4}[./-]\d{1,2}[./-]\d{1,2}", text):
        raise ValueError("날짜 범위는 모집 기간 필터로 직접 지정해 주세요.")
    types = {
        t
        for t in ("아파트", "오피스텔", "다가구주택", "다세대주택", "연립주택", "단독주택")
        if t in text
    }
    if len(types) > 1 or (filters and re.search(r"제외|말고|빼고", text)):
        raise ValueError(
            "제외 조건과 여러 주택 유형은 자동 적용할 수 없습니다. 검색 조건을 직접 지정해 주세요."
        )
    if types:
        filters["houseTyNm"] = next(iter(types))
    if re.search(
        r"\d+(?:\.\d+)?(?:㎡|m²|m2|제곱미터|평)(?:이상|이하|미만|초과|부터|~)", text, re.I
    ):
        raise ValueError(
            "면적 범위는 자동 필터에서 지원하지 않습니다. 공고문에서 면적을 확인해 주세요."
        )
    plan = QueryPlan(filters, requested_fields(text), bool(OPEN.search(text)), question_route(text))
    merge_filters({"brtcNm": selected_region, "signguNm": selected_district}, plan)
    return plan

# 화면과 질문의 필터 병합
def merge_filters(manual, plan):
    result = dict(manual)
    for key, value in plan.filters.items():
        prev = result.get(key)
        if prev is not None and key.startswith(("min_", "max_")):
            value = (max if key.startswith("min_") else min)(prev, value)
        elif prev and (
            region_key(prev) != region_key(value)
            if key == "brtcNm"
            else _compact(prev) != _compact(value)
        ):
            raise ValueError(
                f"선택한 {FIELD_LABELS[key]}({prev})와 질문의 조건({value})이 다릅니다."
            )
        result[key] = value
    for kind, key in MONEY.items():
        low, high = result.get(f"min_{kind}_manwon"), result.get(f"max_{kind}_manwon")
        if high is not None and (low or 0) > high:
            raise ValueError(f"{FIELD_LABELS[key]} 조건의 하한이 상한보다 높습니다.")
    return result

# 적용한 조건을 사용자 문구로 변환
def describe_filters(filters, open_only=False):
    values = [str(filters[key]) for key in ("brtcNm", "signguNm", "houseTyNm") if filters.get(key)]
    for kind, key in MONEY.items():
        for side, limit in (("min", "이상"), ("max", "이하")):
            value = filters.get(f"{side}_{kind}_manwon")
            if value is not None:
                values.append(f"{FIELD_LABELS[key]} {round(value * 10000):,}원 {limit}")
    if filters.get("deadline_to"):
        values.append(f"{filters['deadline_to']}까지 마감")
    if filters.get("date_start"):
        values.append(f"{filters['date_start']} ~ {filters['date_end']} 겹침")
    if open_only:
        values.append("접수 중 (한국 시간)")
    return " · ".join(values)

# 공급조건의 해당 필드 조회
def _fields(offer, key):
    return [
        f
        for f in offer.get("fields", [])
        if (f.get("filter_key") or f.get("field_name")) == key
        and f.get("validation_status") == "verified"
        and f.get("applicability_scope") != "unknown"
    ]

# 접수 마감 시각 해석
def _deadline(value):
    text = str(value or "").strip()
    raw = re.sub(r"[년월./]", "-", text.replace("일", "")).replace(" ", "")
    match = re.fullmatch(
        r"(\d{4})-?(\d{1,2})-?(\d{1,2})(?:T?(\d{2}):?(\d{2})(?::?(\d{2}))?(Z|[+-]\d{2}:?\d{2})?)?",
        raw,
    )
    if not match:
        return None
    year, month, day, hour, minute, second, offset = match.groups()
    try:
        result = date(int(year), int(month), int(day))
        if hour is None:
            return result
        if hour == "24" and minute == "00" and second in (None, "00"):
            result += timedelta(days=1)
            hour = "00"
        stamp = f"{result.isoformat()}T{hour}:{minute}:{second or '00'}"
        if offset not in (None, "Z"):
            offset = offset.replace(":", "")
            offset = offset[:3] + ":" + offset[3:]
        return datetime.fromisoformat(
            stamp + ("+00:00" if offset == "Z" else offset or "+09:00")
        ).astimezone(KST)
    except (ValueError, OverflowError):
        return None

# 기준 시각의 신청 가능 상태 판정
def application_status(offer, now=None):
    now = (now or datetime.now(KST)).astimezone(KST)
    dates = []
    for key in ("beginDe", "endDe"):
        values = {_deadline(f.get("raw_value")) for f in _fields(offer, key)}
        if not values or None in values:
            return "기간 확인 필요"
        times = {v for v in values if isinstance(v, datetime)}
        days = {v.date() if isinstance(v, datetime) else v for v in values}
        if len(days) > 1 or len(times) > 1:
            return "기간 확인 필요"
        dates.append((next(iter(days)), next(iter(times), None)))
    (first, start), (last, end) = dates
    if first > last or (start and end and start >= end):
        return "기간 확인 필요"
    if now.date() > last or (end and now >= end):
        return "마감"
    if now.date() < first or (start and now < start):
        return "접수 예정"
    if (not start and now.date() == first) or (not end and now.date() == last):
        return "시각 확인 필요"
    return "접수 중"

# 한 공급조건 안에서 모든 검색 조건 검사
def evaluate_query_offer(offer, filters, now=None, *, legacy=False):
    if legacy and offer.get("operation") == "split":
        sensitive = {"rentGtn", "mtRntchrg", "houseTyNm", "suplyTyNm"}
        offer = {
            **offer,
            "fields": [
                f
                for f in offer.get("fields", [])
                if not (f.get("source_type") == "api" and f.get("filter_key") in sensitive)
            ],
        }
    status, reasons = evaluate_search_offer(offer, filters)
    if status == "no_match":
        return status, reasons
    district = filters.get("signguNm")
    if district:
        # 양주시와 남양주시처럼 일부 글자가 일치하는 경우를 구분합니다.
        # 긴 지역명에 포함된 일부 글자를 피하고 행정구역 단위로 비교합니다.
        locations = [
            str(f.get("raw_value") or "")
            for f in offer.get("fields", [])
            if (f.get("filter_key") or f.get("field_name")) == "signguNm"
        ]
        if locations and not any(district == d or district in d.split() for d in locations):
            return "no_match", []
    for kind, key in MONEY.items():
        if not any(filters.get(f"{side}_{kind}_manwon") is not None for side in ("min", "max")):
            continue
        fields = _fields(offer, key)
        if any(
            f.get("source_type") == "api" and _compact(f.get("raw_value")) in ("", "0", "0원")
            for f in fields
        ) and not any(f.get("source_type") == "pdf" for f in fields):
            reasons.append(f"{FIELD_LABELS[key]} API 0원 · 원문 확인 필요")
    if filters.get("deadline_to"):
        dates = {_deadline(f.get("raw_value")) for f in _fields(offer, "endDe")}
        dates = {d.date() if isinstance(d, datetime) else d for d in dates}
        if len(dates) != 1 or None in dates:
            reasons.append("마감일 확인 필요")
        elif next(iter(dates)).isoformat() > filters["deadline_to"]:
            return "no_match", []
    if filters.get("open_only"):
        window = application_status(offer, now)
        if window in {"접수 예정", "마감"}:
            return "no_match", []
        if window != "접수 중":
            reasons.append(window)
    return ("possible" if reasons else status), list(dict.fromkeys(reasons))

# 요청한 항목을 공급조건별로 표시
def structured_answers(offers, fields, now=None):
    table = []
    for offer in offers:
        for key in fields or FIELD_LABELS:

            # 답변에 사용할 필드 값 수집
            def values(source):
                result = []
                for f in _fields(offer, key):
                    if f.get("source_type") != source:
                        continue
                    text = str(f.get("raw_value") if f.get("raw_value") is not None else "").strip()
                    if not text:
                        continue
                    if f.get("unit_text") and not text.endswith(str(f["unit_text"])):
                        text += " " + str(f["unit_text"])
                    if source == "pdf" and f.get("page_number"):
                        text += f" · {f['page_number']}쪽"
                    result.append(text)
                return " / ".join(dict.fromkeys(result)) or "미확인"
            table.append(
                {
                    "공고 ID": ", ".join(offer.get("pblanc_ids", [])),
                    "공고/선택지": offer.get("display_name"),
                    "선택지": offer.get("option_label"),
                    "항목": FIELD_LABELS[key],
                    "API 원본값": values("api"),
                    "PDF 근거값": values("pdf"),
                    "접수 상태 (한국 시간)": application_status(offer, now),
                    "offer_id": offer["offer_id"],
                }
            )
    return table
