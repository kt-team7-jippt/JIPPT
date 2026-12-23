"""원공고와 정정·취소 공고 사이의 관계를 확인합니다."""
from __future__ import annotations
import re
from urllib.parse import urlparse, parse_qs
_FIELDS = r"\s*".join(
    r"var\s+" + name + r"\s*=\s*'(\d{0,30})'\s*;"
    for name in ("panId", "currPanId", "panKdCd", "currPanKdCd")
)

# LH 출처 여부 판별
def lh_source(url):
    source = urlparse(url)
    return source.hostname == "apply.lh.or.kr" and source.path.endswith("/selectWrtancInfo.do")

# LH 공고의 버전 단서 추출
def read_lh_version(url, scripts):
    if not lh_source(url):
        return None
    tuples = [item for text in scripts for item in re.findall(_FIELDS, text)]
    roots = {
        v for text in scripts for v in re.findall(r"var\s+sOtxtPanId\s*=\s*'(\d{1,30})'\s*;", text)
    }
    if not tuples:
        return None
    if len(tuples) != 1 or len(roots) > 1:
        return {"error": "ambiguous_metadata"}
    own, current, kind, current_kind = tuples[0]
    if not own or parse_qs(urlparse(url).query).get("panId") != [own]:
        return {"error": "inconsistent_id"}
    return dict(
        own=own,
        current=current,
        kind=kind,
        current_kind=current_kind,
        original=next(iter(roots), own if kind == "01" else ""),
        url=url,
    )

# 원공고·정정·취소 관계의 충돌 확인
def check_lh_versions(versions, current_urls):
    if not versions:
        return "no_signal"
    if any(v.get("error") for v in versions):
        return "metadata_conflict"
    kinds = {v["current_kind"] for v in versions if v["current_kind"]}
    if kinds == {"03"} or any(v["kind"] == "03" for v in versions):
        return "cancelled"
    ids = {v["current"] for v in versions if v["current"]}
    roots = {v["original"] for v in versions if v["original"]}
    if len(ids) > 1 or len(roots) > 1 or len(kinds) > 1:
        return "metadata_conflict"
    if all(
        v["kind"] == "01" and v["current"] in {"", v["own"]} and v["current_kind"] in {"", "01"}
        for v in versions
    ):
        return "ordinary"
    if (
        kinds != {"02"}
        or len(roots) != 1
        or len(ids) != 1
        or any(not v["original"] for v in versions)
    ):
        return "unresolved"
    target = next(iter(ids))
    finals = {v["url"] for v in versions if v["own"] == target and v["kind"] == "02"}
    if not finals or not current_urls or not set(current_urls).issubset(finals):
        return "target_missing_or_conflicting"
    return "consistent"

# 공고 주소를 비교 가능한 형식으로 정리
def canonical_url(value: str) -> str:
    from urllib.parse import urlsplit, urlunsplit
    try:
        parsed = urlsplit(str(value or "").strip())
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError):
        return ""
    if scheme not in {"http", "https"} or not hostname:
        return ""
    host = hostname.lower().rstrip(".")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if port and not (scheme == "http" and port == 80 or scheme == "https" and port == 443):
        host += f":{port}"
    return urlunsplit((scheme, host, parsed.path or "/", parsed.query, ""))
