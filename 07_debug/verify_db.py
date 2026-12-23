"""start.py verify에서 호출한다. 원본은 읽기 전용으로 열고 임시 사본만 초기화한다."""
import argparse
import hashlib
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from notice_registry import NoticeRegistry

TABLES = ("parsed_page", "document", "notice", "pdf_fact", "pdf_option", "canonical_offer",
          "notice_document", "api_row", "correction_relation")

# 건수뿐 아니라 같은 행의 내용까지 비교한다. 실제 원문은 출력하지 않는다.
def fingerprint(db):
    result = {}
    for table in TABLES:
        h = hashlib.sha256()
        count = 0
        for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            h.update(repr(row).encode())
            count += 1
        result[table] = (count, h.hexdigest())
    return result

# SQLite 백업으로 얻은 일관된 사본에서 실제 프로그램의 읽기 함수를 검사한다.
def verify(path):
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder)/"test.sqlite3"
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(copy)) as db:
            src.backup(db)
            if db.execute("pragma integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("DB 무결성 확인 실패")
            before = fingerprint(db)
            reg = NoticeRegistry(copy)
            sizes = [len(reg.latest_complete_parsed_pages(sha,n)) for sha,n in db.execute(
                "SELECT sha256,page_count FROM document WHERE page_count>0")]
            offers = sum(len(reg.canonical_offers_for_run(run)) for run, in db.execute(
                "SELECT DISTINCT run_id FROM canonical_offer"))
            print("파싱 기록", dict(db.execute("SELECT status,count(*) FROM parsed_page GROUP BY status")))
            print("대상 문서",len(sizes),"완전한 문서",sum(map(bool,sizes)),"해당 페이지",sum(sizes),"공급조건",offers)
            after = fingerprint(db)
            for table, (count,digest) in before.items():
                print(table, count, digest[:12], "동일" if before[table]==after[table] else "변경")
            if before != after or offers != before["canonical_offer"][0]:
                raise RuntimeError("초기화 또는 조회 결과가 다릅니다. 원본을 유지하고 차이를 확인하세요.")
            print("무결성 및 주요 테이블 보존 검사 통과")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path",type=Path,help="내려받은 notice_registry.sqlite3 경로")
    try:
        verify(parser.parse_args().path.expanduser())
    except (sqlite3.Error, RuntimeError, OSError) as exc:
        parser.exit(1,f"검사 중단 · {exc}\n")
