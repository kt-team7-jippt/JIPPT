# 평가 사례에서 검색 근거를 확인합니다.
#!/usr/bin/env python3
"""공공임대 RAG 검색 결과에서 정답 쪽과 정답 문구의 순위를 구분한다.

python3 check_evidence.py zpt_공유.zip
python3 check_evidence.py cases.json -k 3
입력 예시와 판정 범위는 함께 제공한 코드 비교 보고서에 있다.
Python 3.9+ 표준 라이브러리만 사용한다. 파일을 수정하거나 모델을 호출하지 않는다.
"""
import argparse
from collections import Counter
from io import BytesIO
import json
from pathlib import Path
import re
from statistics import median
import unicodedata
from zipfile import ZipFile, BadZipFile

# 비교할 문자열 정리
def plain(value):
    return unicodedata.normalize("NFC", str(value or "").strip())

# 공백을 제거해 문구 비교
def compact(value):
    return "".join(plain(value).split())

# 정답 문서와 페이지 적중 여부 확인
def pdf_hit(hit):
    meta = hit.get("metadata") or {}
    pid = (
        hit.get("pblanc_id")
        or hit.get("notice_id")
        or meta.get("notice_id")
        or meta.get("pblanc_id")
    )
    name = (
        hit.get("file_name") or hit.get("filename") or meta.get("file_name") or meta.get("filename")
    )
    digest = (
        hit.get("pdf_sha256")
        or hit.get("sha256")
        or hit.get("file_id")
        or meta.get("pdf_sha256")
        or meta.get("sha256")
        or meta.get("file_id")
    )
    did = plain(hit.get("document_id") or meta.get("document_id"))
    if not digest and did.startswith("sha256:"):
        digest = did[7:]
    page = hit.get("page") or hit.get("page_number") or meta.get("page_number") or meta.get("page")
    if not page:
        match = re.fullmatch(r"PDF\s*(\d+)\s*쪽", plain(hit.get("loc") or meta.get("loc")), re.I)
        if match:
            page = match[1]
    return plain(pid), plain(name), plain(digest).lower(), plain(page), compact(hit.get("text"))

# 정답 근거의 검색 순위 평가
def score(hits, gold, k):
    """정답 후보 중 하나라도 같은 공고·파일·쪽에 맞는 최초 순위를 구한다."""
    if not isinstance(hits, list) or not isinstance(gold, list) or k < 1:
        raise ValueError("hits, gold_evidence는 배열이고 k는 양수여야 합니다.")
    targets = []
    for item in gold:
        pid, name, digest, page, _ = pdf_hit(item)
        words = item.get("contains_any", [])
        if not pid or not page.isdigit() or int(page) < 1 or not (name or digest):
            raise ValueError(
                "각 정답에는 공고 ID, 파일명 또는 SHA-256, 양수인 PDF 쪽수가 필요합니다."
            )
        if not isinstance(words, list) or any(
            not isinstance(w, str) or not compact(w) for w in words
        ):
            raise ValueError("contains_any는 비어 있지 않은 문자열의 배열입니다.")
        targets.append((pid, name, digest, page, [compact(w) for w in words]))
    page_rank = word_rank = None
    for rank, row in enumerate(hits[:k], 1):
        pid, name, digest, page, text = pdf_hit(row)
        for ref_id, ref_file, ref_hash, ref_page, words in targets:
            if (pid, page) != (ref_id, ref_page):
                continue
            if (ref_file and name != ref_file) or (ref_hash and digest != ref_hash):
                continue
            page_rank = page_rank or rank
            if any(w in text for w in words):
                word_rank = word_rank or rank
    return page_rank, word_rank, any(t[-1] for t in targets)

# 압축 안에서 허용된 자료만 읽기
def checked_read(z, path, cap=32 * 1024**2):
    info = z.getinfo(path)
    if info.file_size > cap:
        raise ValueError("입력이 너무 큽니다. " + path)
    return z.read(info)

# 기록된 검색 사례의 평가 자료 준비
def logged_example(path, k):
    """ZIP에서 저장 JSON만 읽는다. 압축 안의 코드는 실행하지 않는다."""
    with ZipFile(path) as z:
        trials = json.loads(checked_read(z, "benchmark_results_abc/evidence.json"))["trials"]
        cases = json.loads(checked_read(z, "eval_7fields_cases.json"))
        inner = checked_read(z, "zpt_vscode_data.zip", 128 * 1024**2)
    with ZipFile(BytesIO(inner)) as z:
        root = "zpt_nationwide_refresh/"
        state = json.loads(checked_read(z, root + "refresh_state.json"))
        chunks = json.loads(checked_read(z, root + "chunks.json"))["chunks"]
    rows = state["catalog"]
    keys = Counter((str(r["pblancId"]), str(r.get("houseSn", ""))) for r in rows)
    print("전국 저장본", state["checked_at"])
    print(
        f'{len(rows)}행 / {len(set(a for a,b in keys))}공고 / 복합키 {len(keys)}개 / 여러 행을 가리키는 키 {sum(n>1 for n in keys.values())}개'
    )
    print(f'복합키별로 1행만 남기면 {len(rows)-len(keys)}행을 잃음')
    print(
        "보증금과 월세가 모두 숫자 0인 행",
        sum(r.get("rentGtn") == r.get("mtRntchrg") == 0 for r in rows),
    )
    case = next((c for c in cases if c["id"] == "Q02"), None)
    if not case or not case.get("gold_evidence"):
        raise ValueError("Q02 대조 기준이 없습니다.")
    gold = case["gold_evidence"]
    print("\nQ02", case["question"])
    if k > 3:
        raise ValueError("제공된 로그의 최종 검색 순위는 3위까지입니다.")
    for mode in "ABC":
        part = [
            t
            for t in trials
            if t["mode"] == mode and t["case"] == "Q02" and t["question"] == case["question"]
        ]
        if not part:
            raise ValueError("질문이 같은 Q02 로그를 찾지 못했습니다.")
        checks = [score(t["hits"], gold, k) for t in part]
        ms = median(t["total_s"] for t in part) * 1000
        print(
            f'{mode}  후보 {part[0]["candidates"]:,}개  중앙값 {ms:.2f}ms  상위 {k}개 쪽 일치 {sum(bool(p) for p,w,a in checks)}/{len(part)}  문구 일치 {sum(bool(w) for p,w,a in checks)}/{len(part)}'
        )
        if mode == "C":
            pool = [t["pool_hits"] for t in part]
            print(
                f'   재정렬 전 후보 중 문구가 나온 시행 {sum(bool(score(h,gold,len(h))[1]) for h in pool if h)}/{len(pool)}'
            )
    scoped = [c for c in chunks if str(c["metadata"].get("notice_id")) == str(gold[0]["notice_id"])]
    with_answer = [c for c in scoped if score([c], gold, 1)[1]]
    print(
        f'공고 {gold[0]["notice_id"]}의 저장 청크 {len(scoped):,}개 중 파일·쪽·문구 모두 일치 {len(with_answer)}개'
    )
    print(
        "저장 로그를 다른 평가 파일의 Q02 기준으로 대조했습니다. 모델 답변의 정확도는 평가하지 않습니다."
    )

# 여러 질문의 검색 성능 집계
def run_cases(cases, k):
    if not isinstance(cases, list) or not cases:
        raise ValueError("하나 이상의 평가 사례를 JSON 배열로 입력하세요.")
    page_total = word_total = page_count = word_count = 0
    for n, case in enumerate(cases, 1):
        label = case.get("id", n)
        gold = case.get("gold_evidence", [])
        if not gold:
            print(label, "미채점 · 정답 없음")
            continue
        page, word, check_words = score(case["hits"], gold, k)
        page_total += 1
        page_count += bool(page)
        word_total += check_words
        word_count += bool(word)
        print(
            label,
            "쪽 순위",
            page or "없음",
            "/ 문구 순위",
            (word or "없음") if check_words else "미채점",
        )
    print(
        f"상위 {k}개 중 하나 이상 일치  쪽 {page_count}/{page_total}  문구 {word_count}/{word_total}  (분모 0은 평가 제외)"
    )

# 평가 파일을 읽고 결과 출력
def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("input", type=Path, help="zpt_공유.zip 또는 평가 사례 JSON")
    parser.add_argument("-k", type=int, default=3, help="상위 몇 개를 볼지 지정 (기본 3)")
    a = parser.parse_args()
    if a.k < 1:
        parser.error("k는 양수여야 합니다.")
    try:
        if a.input.suffix.lower() == ".zip":
            logged_example(a.input, a.k)
        else:
            run_cases(json.loads(a.input.read_text(encoding="utf-8-sig")), a.k)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, BadZipFile) as err:
        parser.error(f"입력 파일을 확인하세요. {err}")
if __name__ == "__main__":
    main()
