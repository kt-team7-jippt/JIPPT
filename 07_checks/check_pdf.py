"""앱과 같은 수집 함수로 공고 한 건을 확인합니다. 전국 DB는 변경하지 않습니다."""

from datetime import datetime
import json
import os
from pathlib import Path
import sys
from notice_browser import inspect_and_download_notice_pdfs, _validate_pdf
from notice_versions import lh_source

DEFAULT = "https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/selectWrtancInfo.do?panId=2015122300021191&ccrCnntSysDsCd=03&uppAisTpCd=06&aisTpCd=10&mi=1026"


def check_one(url, data_dir):
    if not (url.startswith("https://apply.lh.or.kr/") and lh_source(url)):
        raise ValueError("LH 청약플러스 공고 상세 URL을 사용하세요.")
    folder = (
        Path(data_dir).parent / "pdf_test" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        if data_dir
        else None
    )
    if folder:
        folder.mkdir(parents=True)
    report = inspect_and_download_notice_pdfs(
        url, "", direct_only=True, progress_callback=lambda e: print(e["message"], flush=True)
    )
    saved = 0
    for item in report["attachments"]:
        data = item.pop("_content", None)
        if not data:
            continue
        info = _validate_pdf(data, 60_000_000)
        if folder:
            path = folder / (info["sha256"] + ".pdf")
            path.write_bytes(data)
            item["file_path"] = str(path)
        print(
            item["file_name"], info["page_count"], "쪽", info["byte_size"], "bytes", info["sha256"]
        )
        saved += 1
    if folder:
        (folder / "audit.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
    print(
        "수집 방식",
        report.get("collection_method"),
        "검증",
        saved,
        "개",
        folder or "메모리 점검 · 저장 안 함",
    )
    return folder, saved


if __name__ == "__main__":
    try:
        folder, count = check_one(
            sys.argv[1] if len(sys.argv) > 1 else DEFAULT, os.environ.get("NOTICE_DATA_DIR")
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc))
    raise SystemExit(0 if count else 1)
