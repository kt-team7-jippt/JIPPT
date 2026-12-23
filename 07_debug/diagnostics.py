"""서비스 함수를 재사용한다. 진단 중 운영 DB를 생성·수정하지 않는다."""
import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from getpass import getpass
from pathlib import Path

from team_settings import settings
from error_location import error_location
from notice_registry import NoticeRegistry, _RegistryConnection
from notice_query import parse_question, question_route, evaluate_query_offer, merge_filters
from notice_chunks import _pages_to_index_chunks
from notice_field_search import build_pdf_search_offers

MENU = {
    1: "마이홈 API 조회 [외부 요청]", 2: "저장된 API 원본 행", 3: "LH PDF 다운로드 검사 [외부 요청]",
    4: "페이지 파싱 상태와 저장 원문", 5: "메타데이터와 필드 출처", 6: "API와 PDF 연결 재현",
    7: "저장된 페이지로 청킹 재실행", 8: "SQLite 실행별 요약", 9: "Chroma 검색 상태 [Colab]",
    10: "질문 의도와 조건", 11: "지역 필터와 검토 사유", 12: "검색 청크와 거리 [Colab]",
    13: "Qwen 요청 근거와 검증 결과 [Colab GPU]",
}


def show(value):
    # 터미널에서 한글 필드와 원문을 잘리지 않게 표시한다.
    print(json.dumps(value, ensure_ascii=False, default=str, indent=2))


class Snapshot(NoticeRegistry):
    """기존 조회 메서드는 그대로 쓰고 DB 초기화와 쓰기는 막는다."""
    def __init__(self, path):
        self.path = Path(path).expanduser().resolve().as_uri() + "?mode=ro"

    def connect(self):
        db = sqlite3.connect(self.path, uri=True, factory=_RegistryConnection)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        return db


def documents(db, run, pid):
    # 현재 연결된 문서만 대상으로 삼고 중복 파싱 버전을 섞지 않는다.
    mappings = db.execute("""SELECT n.*, d.file_name,d.page_count FROM notice_document n
        JOIN document d USING(sha256) WHERE run_id=? AND pblanc_id=?
        AND current_status='current' AND link_status IN ('confirmed','shared_source')""", (run, pid))
    docs = []
    for m in mappings:
        digest = m["sha256"]
        records = db.execute("SELECT * FROM parsed_page WHERE sha256=? ORDER BY page_number", (digest,)).fetchall()
        print(m["file_name"], dict(Counter(r["status"] for r in records)))
        versions = {(r["parser_name"],r["model_name"],r["prompt_fingerprint"]) for r in records}
        if len(versions) > 1:
            print("파서 버전이 여러 개여서 재현에서 제외합니다.")
            continue
        pages = [json.loads(r["structured_json"]) for r in records if r["status"] == "parsed"]
        if pages:
            docs.append(dict(sha256=digest, document_id="sha256:"+digest, pages=pages,
                pblanc_ids={pid}, shared_source=m["link_status"]=="shared_source",
                file_name=m["file_name"], complete=len(pages)==m["page_count"], source_urls=[]))
    return docs


def summary(offers):
    # 검토용 API 행을 별도 집계한다. 건수는 공고 수가 아닌 공급조건 수다.
    return dict(Counter("API 연결 미확인" if o["validation"].get("api_only_review")
                        else o["status"] for o in offers))


def search(n, cfg, opt):
    # 개인 서버가 현재 유효하다고 판단한 문서만 조회한다.
    from colab_client import RemoteRegistry
    from notice_pipeline import search_remote_colab_by_notice, answer_remote_colab
    url, token = cfg["COLAB_API_URL"].rstrip("/"), cfg["COLAB_BEARER_TOKEN"]
    import re
    if not re.fullmatch(r"https://[a-zA-Z0-9-]+(?:[.][a-zA-Z0-9-]+)+",url) or not token:
        raise ValueError("Colab 주소와 토큰을 확인하세요.")
    reg = RemoteRegistry(url, token)
    run = opt.run or reg.list_runs()[0]["run_id"]
    pid = opt.pid or input("공고 ID > ").strip()
    ids = [o["offer_id"] for o in reg.canonical_offers_for_run(run) if pid in map(str,o["pblanc_ids"])]
    scopes = [s for s in reg.current_documents_by_notice_for_offers(run, ids) if str(s["pblanc_id"]) == pid]
    if not scopes:
        print("검색 가능한 현재 PDF가 없습니다. 공고 ID와 실행 ID를 확인하세요.")
        return
    q = opt.question or input("질문 > ")
    results = search_remote_colab_by_notice(q, url, token, scopes, top_k_per_notice=3)
    hits, coverage = [], []
    for r in results:
        coverage.append({k:r.get(k) for k in ("pblanc_id","display_name","status","best_distance","max_distance","distance_rule")})
        for hit in r.get("hits", []):
            doc = reg.document_for_id(hit["metadata"]["document_id"]) or {}
            hit.update(pblanc_id=r["pblanc_id"], display_name=r.get("display_name"), file_name=doc.get("file_name") or "미확인")
            hit["metadata"]["file_name"] = hit["file_name"]
            hits.append(hit)
    show(coverage)
    if n != 9:
        show(hits)
    if n == 13 and hits:
        show(answer_remote_colab(q,url,token,hits,notice_coverage=coverage))


def offline(n, cfg, opt):
    # Drive에서 내려받은 DB 복사본을 열고 지정한 실행만 조회한다.
    path = opt.db or cfg["DEBUG_DB_PATH"] or input("notice_registry.sqlite3 경로 > ").strip()
    reg = Snapshot(path)
    with closing(reg.connect()) as db:
        runs = db.execute("SELECT run_id,created_at,status,fetched_rows FROM api_run ORDER BY created_at DESC").fetchall()
        if not runs:
            print("저장된 실행이 없습니다.")
            return
        run = opt.run or runs[0]["run_id"]
        if not any(r["run_id"] == run for r in runs):
            print("실행 ID를 확인하세요.")
            return
        print("조회 실행", run)
        if n == 8:
            show([dict(r) for r in runs])
            show(summary(reg.canonical_offers_for_run(run)))
            return
        if n == 11:
            region = opt.region or input("시도 > ").strip()
            if not region:
                raise ValueError("지역이 필요합니다.")
            plan = parse_question(opt.question or "", region)
            filters = merge_filters({"brtcNm":region}, plan)
            filters["open_only"] = plan.open_only
            states = {str(x["pblanc_id"]):x for x in reg.list_lifecycle(include_archived=True)}
            counts = Counter()
            for o in reg.canonical_offers_for_run(run):
                life = [states.get(str(i),{}) for i in o["pblanc_ids"]]
                if life and not any(x.get("effective_lifecycle_status",x.get("lifecycle_status","unknown_period")) in ("active","unknown_period") for x in life):
                    counts["종료 등 숨김"] += 1
                    continue
                status, reasons = evaluate_query_offer(o, filters, legacy=o["validation"].get("projection") != "pdf_led_v1")
                counts[status] += 1
                if status != "no_match":
                    print(o["pblanc_ids"],o["display_name"],status,reasons)
            show(counts)
            return
        pid = opt.pid or input("공고 ID (2번은 Enter로 전체 ID 목록) > ").strip()
        rows = reg.rows_for_run(run)
        if n == 2 and not pid:
            show(Counter(str(r["pblanc_id"]) for r in rows))
            return
        rows = [r for r in rows if str(r["pblanc_id"])==pid]
        if not rows:
            print("해당 실행에 없는 공고입니다.")
            return
        if n == 2:
            show([r["row"] for r in rows])
            return
        offers = [o for o in reg.canonical_offers_for_run(run) if pid in map(str,o["pblanc_ids"])]
        if n == 5:
            show([{k:o.get(k) for k in ("display_name","option_label","fields","validation")} for o in offers])
            return
        docs = documents(db,run,pid)
        if not docs:
            print("사용 가능한 현재 파싱 페이지 없음")
        if n == 4:
            for doc in docs:
                show([p for p in doc["pages"] if p["page_number"]==opt.page])
        if n == 6:
            print("저장된 공급조건",summary(offers),"· 현재 코드 단일 공고 재현 (정정 묶음 및 Gemini 재검토 제외)")
            trace = {}
            projected = build_pdf_search_offers(rows, docs, "debug:"+pid, run, link_notes=trace)
            show(trace)
            print("API 원본",len(rows),"행 · 재구성한 PDF 조건",len(projected),"행")
        if n == 7:
            for doc, chunks in _pages_to_index_chunks(docs).items():
                print(doc,len(chunks),"개")
                show([c for c in chunks if c["metadata"]["page_number"]==opt.page])


def execute(n,opt):
    # 외부 요청은 선택한 메뉴에서만 명시적으로 시작한다.
    cfg = settings()
    if n == 10:
        q = opt.question or input("질문 > ")
        show({**vars(parse_question(q,opt.region)), "route":question_route(q)})
    elif n == 1:
        from myhome_api import fetch_myhome_api
        rows, stats = fetch_myhome_api(cfg["MYHOME_API_KEY"] or getpass("마이홈 키 > "))
        show(stats)
        show([r for r in rows if str(r.get("pblancId"))==opt.pid] if opt.pid else rows[:1])
    elif n == 3:
        from check_pdf import check_one
        check_one(input("LH 공고 상세 HTTPS 주소 > ").strip(), None)
    elif n in (9,12,13):
        search(n,cfg,opt)
    else:
        offline(n,cfg,opt)


def main():
    # 번호를 직접 주면 한 번만 실행한다. 대화형 메뉴는 0으로 종료한다.
    parser = argparse.ArgumentParser(description="JIPPT 기능별 독립 검사")
    parser.add_argument("menu",type=int,nargs="?",choices=MENU)
    for name in ("pid","db","run","region","question"):
        parser.add_argument("--"+name)
    parser.add_argument("--page",type=int,default=1)
    opt = parser.parse_args()
    while True:
        n = opt.menu
        if n is None:
            for k,v in MENU.items():
                print(k,v)
            value = input("실행 번호 (0 종료) > ").strip()
            if value=="0":
                return
            if not value.isdecimal() or int(value) not in MENU:
                continue
            n=int(value)
        try:
            execute(n,opt)
        except Exception as exc:
            if n in (1,3,9,12,13):
                print("요청 실패",type(exc).__name__,"· 주소, 키, Colab 연결 상태를 확인하세요. 인증정보 보호를 위해 상세 응답은 숨깁니다.")
            else:
                print("진단 실패",type(exc).__name__,str(exc))
            print(error_location(exc))
            if opt.menu:
                raise SystemExit(1)
        if opt.menu:
            return
