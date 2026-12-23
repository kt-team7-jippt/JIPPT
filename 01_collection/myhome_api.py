"""마이홈 목록과 페이지 검증, 공고별 묶음 및 공식 첨부 주소 추출."""

from __future__ import annotations
import hashlib, json, sys, time
from typing import Callable
from urllib.parse import urlparse

API_URL = "https://apis.data.go.kr/1613000/HWSPR02/rsdtRcritNtcList"


# 마이홈 응답 행의 필수 항목 검사
def validate_api_rows(api_rows: list[dict]) -> dict:
    issues, valid = [], []
    for i, api_row in enumerate(api_rows):
        if not isinstance(api_row, dict):
            issues.append({"row_index": i, "issue": "row_not_object"})
            continue
        if not str(api_row.get("pblancId") or "").strip():
            issues.append({"row_index": i, "issue": "missing_pblancId"})
        else:
            valid.append(api_row)
    return {"input_rows": len(api_rows), "valid_rows": len(valid), "issues": issues, "rows": valid}


# API 응답에서 공급 행과 전체 건수 추출
def unpack_api_payload(payload: dict | list) -> tuple[list[dict], int | None]:
    # 전체 건수가 없는 목록은 원본을 보관하되 수집 완료 여부를 미확인으로 둡니다.
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)], None
    if not isinstance(payload, dict):
        return [], None
    if isinstance(payload.get("rows"), list):
        try:
            total = int(payload["totalCount"]) if payload.get("totalCount") is not None else None
        except (TypeError, ValueError):
            total = None
        return [x for x in payload["rows"] if isinstance(x, dict)], total

    # 중첩 응답에서 본문 탐색
    def find_body(obj):
        if isinstance(obj, dict):
            if "rsdtRcritNtcList_body" in obj:
                return obj["rsdtRcritNtcList_body"]
            if "item" in obj or "items" in obj:
                return obj
            for value in obj.values():
                found = find_body(value)
                if found is not None:
                    return found
        elif isinstance(obj, list):
            for value in obj:
                found = find_body(value)
                if found is not None:
                    return found
        return None

    body = payload.get("rsdtRcritNtcList") or find_body(payload) or payload
    if not isinstance(body, dict):
        return [], None
    container = body.get("items", body)
    items = container.get("item", []) if isinstance(container, dict) else container
    items = [items] if isinstance(items, dict) else items or []
    raw_total = body.get("totalCount")
    if raw_total is None and isinstance(container, dict):
        raw_total = container.get("totalCount")
    try:
        total = int(raw_total) if raw_total is not None else None
    except (TypeError, ValueError):
        total = None
    return [x for x in items if isinstance(x, dict)], total


# 마이홈 API의 전체 페이지 조회
class MyHomeError(RuntimeError):
    """사용자에게 공개 가능한 진단만 담는다."""


def normalized_key(value):
    from urllib.parse import unquote

    key = unquote(str(value or "").strip())
    if not key or not key.isascii() or any(c.isspace() for c in key) or "%" in key:
        raise MyHomeError(
            "인증키에 공백이나 잘못된 문자가 있습니다. 공공데이터포털의 일반 인증키만 입력하세요."
        )
    return key


def read_page(http_session, query):
    import requests

    prefix = f"마이홈 {query['pageNo']}쪽"
    response = None
    try:
        response = http_session.get(API_URL, params=query, timeout=(15, 60))
        response.raise_for_status()
    except requests.HTTPError as exc:
        code = getattr(exc.response, "status_code", None) or getattr(response, "status_code", None)
        reason = {
            400: "요청 형식과 일반 인증키를 확인하세요.",
            401: "인증키가 유효한지 확인하세요.",
            403: "마이홈 서비스 활용 승인과 키의 접근 권한을 확인하세요.",
            404: "서비스 URL을 확인하세요.",
            429: "요청 한도와 호출 빈도를 확인하세요.",
        }.get(
            code,
            (
                "제공기관 응답 오류입니다. 잠시 후 다시 확인하세요."
                if code and code >= 500
                else "요청 권한과 서비스 상태를 확인하세요."
            ),
        )
        raise MyHomeError(f"{prefix} HTTP {code} · {reason}") from None
    except requests.RequestException as exc:
        raise MyHomeError(
            f"{prefix} 연결 실패 · {type(exc).__name__} · 네트워크와 API 응답 시간을 확인하세요."
        ) from None
    try:
        payload = response.json()
    except ValueError:
        import re

        raw = str(getattr(response, "text", ""))[:4096]
        code = re.search(r"<returnReasonCode>\s*([0-9]{1,3})\s*</returnReasonCode>", raw)
        if not code:
            raise MyHomeError(
                f"{prefix} · JSON 응답이 아닙니다. 인증키와 서비스 상태를 확인하세요."
            ) from None
        payload = {"response": {"header": {"resultCode": code.group(1)}}}
    header = {}
    if isinstance(payload, dict):
        for name in ("response", "rsdtRcritNtcList", "rsdtRcritNtcList_header"):
            item = payload.get(name)
            if isinstance(item, dict):
                header = item.get("header") or (item if "resultCode" in item else {})
                if header:
                    break
        header = header or payload.get("header") or {}
    if not isinstance(header, dict):
        raise MyHomeError("마이홈 응답 헤더 형식을 확인하세요.")
    code = str(header.get("resultCode", "00")).strip().zfill(2)
    if code not in ("00", "03"):
        cause = {
            "20": "서비스 활용 승인 확인",
            "22": "요청 한도 확인",
            "30": "등록된 인증키 확인",
            "31": "인증키 유효 기간 확인",
            "32": "등록 IP 확인",
        }.get(code, "인증키와 서비스 상태 확인")
        raise MyHomeError(
            f"{prefix} · 제공기관 코드 {code if code.isdecimal() and len(code)<=4 else '미확인'} · {cause}"
        )
    return payload, code


def probe_myhome(key):
    import requests

    started = time.monotonic()
    with requests.Session() as session:
        payload, code = read_page(
            session, dict(serviceKey=normalized_key(key), type="json", numOfRows=1, pageNo=1)
        )
    api_rows, total = unpack_api_payload(payload)
    if not api_rows:
        raise MyHomeError("마이홈 응답에 공고가 없습니다. 응답 형식과 제공 상태를 확인하세요.")
    count = f"{total:,}행" if total is not None else "미제공"
    return (f"마이홈 첫 페이지 확인 완료 · {len(api_rows)}행 수신 · API 전체 {count} · "
            f"{time.monotonic()-started:.2f}초 · myhome_api.py → read_page → unpack_api_payload")


def fetch_myhome_api(
    service_key: str,
    params: dict | None = None,
    session=None,
    progress_callback: Callable[[dict], None] | None = None,
) -> tuple[list[dict], dict]:
    import requests

    http_session = session or requests.Session()
    # page_rows는 이번 응답 한 쪽, api_rows는 지금까지 받은 모든 원본입니다.
    api_rows = []
    page_no = 1
    reported_total = None
    page_signatures = set()
    snapshot_issues = []
    base = {
        "serviceKey": normalized_key(service_key),
        "type": "json",
        "numOfRows": 100,
        "pageNo": 1,
    }
    base.update(params or {})
    notice_ids = set()
    received_count = None
    latency = None

    def report(phase, message):
        if not progress_callback:
            return
        # 원본 응답, 요청 URL, 인증키는 진행 기록에 보내지 않습니다.
        detail = dict(phase=phase, page=page_no, batch=int(base["numOfRows"]),
                      rows=len(api_rows), received=received_count, reported=reported_total,
                      notices=len(notice_ids), response_seconds=latency,
                      source=f"myhome_api.py:{sys._getframe(1).f_lineno} · fetch_myhome_api")
        try:
            progress_callback(dict(stage="api", message=message, current=len(api_rows),
                                   total=reported_total, detail=detail))
        except Exception:
            pass

    while True:
        query = dict(base, pageNo=page_no)
        received_count = latency = None
        report("request", f"{page_no}쪽 요청 · read_page 응답 대기")
        started = time.monotonic()
        try:
            payload, result_code = read_page(http_session, query)
        except MyHomeError:
            latency = round(time.monotonic() - started, 2)
            report("error", f"{page_no}쪽 수신 실패 · 연결 또는 응답 오류")
            raise
        latency = round(time.monotonic() - started, 2)
        if result_code == "03":
            # 응답이 비었거나 실패한 경우 이전 전국 공고 전체를 사라진 것으로 처리하지 않습니다.
            snapshot_issues.append("no_data_response")
            received_count = 0
            report("empty", f"{page_no}쪽 자료 없음 · 제공기관 코드 03")
            break
        page_rows, page_total = unpack_api_payload(payload)
        received_count = len(page_rows)
        notice_ids.update(str(api_row["pblancId"]).strip() for api_row in page_rows if str(api_row.get("pblancId") or "").strip())
        if page_total is not None:
            if reported_total is not None and page_total != reported_total:
                snapshot_issues.append("reported_total_changed_during_pagination")
            reported_total = page_total
        page_signature = hashlib.sha256(
            json.dumps(
                page_rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
            ).encode("utf-8")
        ).hexdigest()
        if page_rows and page_signature in page_signatures:
            snapshot_issues.append("repeated_page_payload_before_reported_total")
        page_signatures.add(page_signature)
        api_rows.extend(page_rows)
        report("received", f"{page_no}쪽 {received_count:,}행 수신 · 누적 {len(api_rows):,}행 · {latency:.2f}초")
        if "repeated_page_payload_before_reported_total" in snapshot_issues:
            report("warning", f"{page_no}쪽에 같은 페이지가 반복되어 조회 중단")
        if "reported_total_changed_during_pagination" in snapshot_issues:
            report("warning", "조회 도중 API가 알려준 전체 행 수 변경")
        if (
            not page_rows
            or (reported_total is not None and len(api_rows) >= reported_total)
            or (reported_total is None and len(page_rows) < int(base["numOfRows"]))
        ):
            break
        if snapshot_issues and "repeated_page_payload_before_reported_total" in snapshot_issues:
            break
        page_no += 1
        if page_no > 10000:
            raise RuntimeError("API 페이지네이션 안전 제한 초과")
    report("validate", f"{page_no}쪽까지 수신 · 공고 ID와 전체 행 수 검증")
    if not api_rows:
        snapshot_issues.append("empty_nationwide_response")
    if validate_api_rows(api_rows)["issues"]:
        snapshot_issues.append("invalid_notice_rows")
    matches = (
        (reported_total == len(api_rows) and not snapshot_issues)
        if reported_total is not None
        else None
    )
    result = "전체 행 수 확인" if matches else "전체 수집 여부 미확인"
    report("complete", f"조회 종료 · {result} · {len(api_rows):,}행 · 공고 {len(notice_ids):,}개")
    return api_rows, {
        "reported_total": reported_total,
        "fetched_rows": len(api_rows),
        "pages_fetched": page_no,
        "matches": matches,
        "snapshot_complete": matches is True,
        "snapshot_issues": snapshot_issues,
    }


# 공고 ID별 공급 행 묶기
def group_notices(api_rows: list[dict]) -> dict[str, dict]:
    result = {}
    for i, api_row in enumerate(api_rows):
        pid = str(api_row.get("pblancId", "")).strip()
        if not pid:
            continue
        item = result.setdefault(pid, {"pblancId": pid, "rows": [], "source_row_indexes": []})
        item["rows"].append(dict(api_row))
        item["source_row_indexes"].append(i)
    return result


# 웹 주소의 형식 확인
def _valid_http_url(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = urlparse(value.strip())
        return (
            parsed.scheme in ("https", "http")
            and bool(parsed.hostname)
            and (parsed.port is None or 0 < parsed.port < 65536)
        )
    except (TypeError, ValueError):
        return False


# 공고별 공식 주소 수집
def api_urls(notice: dict) -> list[dict]:
    found, seen = [], set()
    for i, api_row in enumerate(notice["rows"]):
        raw_value = api_row.get("url")
        value = raw_value.strip() if isinstance(raw_value, str) else raw_value
        if _valid_http_url(value) and value not in seen:
            found.append({"url": value, "source": f"api_row[{i}].url"})
            seen.add(value)
    return found


# API에 기재된 첨부파일 주소 추출
def api_direct_files(notice: dict) -> list[dict]:
    result = []
    seen = set()
    for row_index, api_row in enumerate(notice["rows"]):
        for key, value in api_row.items():
            name = str(key).lower()
            if (
                any(token in name for token in ("pdf", "file", "attach", "atch", "download"))
                and _valid_http_url(value)
                and value not in seen
            ):
                result.append({"url": value, "source": f"api_row[{row_index}].{key}"})
                seen.add(value)
    return result
