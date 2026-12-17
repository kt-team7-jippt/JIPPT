"""임시 폴더에 예시 데이터를 준비하고 데모 화면을 엽니다."""
from __future__ import annotations
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from notice_pipeline import run_pipeline, _store_pdf
from notice_registry import NoticeRegistry
ROOT = Path(__file__).resolve().parent.parent

# 임시 데이터 폴더에 체험용 공고 생성
def prepare(root: Path):
    import pymupdf
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if (root / "notice_registry.sqlite3").exists():
        raise ValueError("데모 데이터는 빈 임시 폴더에서만 만듭니다.")
    db = NoticeRegistry(root / "notice_registry.sqlite3")
    raw_id = "demo_source"
    url = "https://demo.invalid/notice"
    pid = "DEMO"
    rows = [
        {
            "pblancId": pid,
            "pblancNm": "[가상] 의왕 예제 주택",
            "url": url,
            "brtcNm": "경기도",
            "signguNm": "의왕시",
            "beginDe": "20261201",
            "endDe": "20261231",
        }
    ]
    db.start_run(raw_id, {"source": "demo"}, 1, 1)
    db.save_api_rows(raw_id, rows)
    db.save_inspection(
        raw_id, url, {"input_url": url, "correction_check_status": "checked"}, "checked"
    )
    options = []
    lines = ["가상 예제 공고 / 실제 모집 정보가 아닙니다.", "경기도 의왕시", ""]
    for name, deposit, rent in (("26형", "1000", "35"), ("36형", "2000", "20")):
        facts = [
            dict(
                field_name=field,
                value=value,
                unit=unit,
                confidence_status="explicit",
                condition=None,
                subject=name,
            )
            for field, value, unit in (
                ("housing_type", name, None),
                ("deposit", deposit, "만원"),
                ("monthly_rent", rent, "만원"),
            )
        ]
        options.append({"label": name, "applicability_text": name, "facts": facts})
        lines.append(f"{name}       보증금 {deposit}만원       월세 {rent}만원")
    lines.extend(["", "공고 공통", "신청 장소는 가상 주택 안내실입니다."])
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 85), "\n".join(lines), fontname="korea", fontsize=13, lineheight=1.8)
        data = doc.tobytes()
    digest = hashlib.sha256(data).hexdigest()
    _store_pdf(root, db, data, "가상공고.pdf", digest, 1)
    db.save_mapping(
        raw_id,
        pid,
        digest,
        "main_notice",
        "ordinary",
        "full",
        "current",
        "confirmed",
        {"source_page": url, "file_url": url + "/demo.pdf", "source_type": "original"},
    )
    db.save_parsed_page(
        digest,
        1,
        "demo_structured",
        "demo",
        "demo",
        "parsed",
        {
            "page_number": 1,
            "elements": [
                {"element_id": "t1", "type": "table", "options": options},
                {
                    "element_id": "a1",
                    "type": "paragraph",
                    "title": "공고 공통",
                    "content": lines[-1],
                },
            ],
        },
    )
    db.finish_run(raw_id, "complete", {"chroma_location": "windows_local"})
    return run_pipeline(rows, str(root), recovery_run_id=raw_id, expected_api_rows=1)

# 체험용 데이터로 Streamlit 실행
def main():
    with tempfile.TemporaryDirectory(prefix="rental_demo_") as tmp:
        result = prepare(Path(tmp))
        if result["canonical_offers"]["ready_for_filter"] != 2:
            raise RuntimeError("데모 검색 행 점검 실패")
        env = dict(
            os.environ,
            NOTICE_DATA_DIR=tmp,
            NOTICE_DEMO="1",
            GEMINI_API_KEY="",
            MYHOME_API_KEY="",
            COLAB_INDEX_URL="",
            RAG_INDEX_TOKEN="",
            STREAMLIT_BROWSER_GATHER_USAGE_STATS="false",
        )
        return subprocess.call(
            [
                sys.executable,
                "-m",
                "streamlit",
                "run",
                "06_ui/notice_pipeline_app.py",
                "--server.address",
                "127.0.0.1",
            ],
            env=env,
            cwd=ROOT,
        )
if __name__ == "__main__":
    raise SystemExit(main())
