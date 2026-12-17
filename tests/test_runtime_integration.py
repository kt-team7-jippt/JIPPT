# 이 파일의 테스트는 start.py test로 실행합니다.
"""외부 서비스 호출 없이 동작을 확인하는 자동 검사입니다."""
from __future__ import annotations
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock
import notice_pipeline as p
from test_integrated import sample_page, seed, URL, ROWS
from test_notice_pipeline_mock import attachment
from notice_registry import NoticeRegistry
ROOT = Path(__file__).resolve().parent

# 테스트 의존성 사용 가능 여부 점검
def available(*names):
    try:
        return all(importlib.util.find_spec(m) is not None for m in names)
    except (ImportError, ValueError):
        return False

# 테스트용 문서 생성
def pdf(n):
    import fitz
    with fitz.open() as doc:
        for i in range(1, n + 1):
            doc.new_page().insert_text((30, 80), f"test notice page {i}")
        return doc.tobytes()
class Client:

    # 테스트 객체의 초기 상태 설정
    def __init__(self, stop=0):
        self.calls = []
        self.models = self
        self.stop = stop

    # 모델 응답 재현
    def generate_content(self, model, contents, config):
        import fitz
        with fitz.open(stream=contents[0].inline_data.data, filetype="pdf") as src:
            n = int(src[0].get_text().split()[-1])
        self.calls.append(n)
        if self.stop == n:
            os._exit(42)
        return SimpleNamespace(
            text=json.dumps(sample_page(n), ensure_ascii=False), response_id=f"mock-{n}"
        )

    # 자원 종료 동작 재현
    def close(self):
        pass
class Vectors:

    # 시험용 임베딩 생성
    def encode(self, texts, **kwargs):
        import numpy as np
        return np.array([[1.0, 0.0] if "218호" not in text else [0.0, 1.0] for text in texts])

# 실행 도중 강제 종료 상황 재현
def run_crash(root):
    client = Client(stop=2)
    data = (Path(root) / "input.pdf").read_bytes()
    with patch("notice_pipeline.create_gemini_client", return_value=client):
        p.run_pipeline(
            ROWS,
            root,
            gemini_api_key="mock",
            expected_api_rows=1,
            browser_inspector=lambda u: inspect(u, data),
        )

# 브라우저 조사 결과 모의 생성
def inspect(url, data):
    return {
        "input_url": url,
        "correction_check_status": "checked",
        "attachments": [attachment("https://files.test/demo.pdf", data, url)],
    }
class RealLibraries(unittest.TestCase):

    # 각 테스트의 독립 실행 환경 준비
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(
            os.environ,
            {
                "ANONYMIZED_TELEMETRY": "False",
                "HF_HUB_OFFLINE": "1",
                "STREAMLIT_BROWSER_GATHER_USAGE_STATS": "false",
                "NOTICE_DATA_DIR": tmp.name,
                "COLAB_INDEX_URL": "",
                "RAG_INDEX_TOKEN": "offline-test",
                "MYHOME_API_KEY": "",
                "GEMINI_API_KEY": "",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    # 강제 중단과 재개 검증
    @unittest.skipUnless(available("fitz", "google.genai"), "requires PyMuPDF + google-genai")
    def test_hard_exit_mid_page_then_budget_then_repeat(self):
        data = pdf(3)
        (self.root / "input.pdf").write_bytes(data)
        process = subprocess.run(
            [sys.executable, str(ROOT / "test_runtime_integration.py"), "--crash", str(self.root)],
            timeout=60,
            capture_output=True,
            text=True,
            encoding="utf8",
            errors="replace",
        )
        self.assertEqual(process.returncode, 42, process.stderr[-900:])
        client = Client()

        # 갱신 작업 실행
        def refresh(cap):
            with patch("notice_pipeline.create_gemini_client", return_value=client), patch(
                "notice_pipeline.build_chroma", return_value=1
            ):
                return p.run_pipeline(
                    ROWS,
                    str(self.root),
                    gemini_api_key="mock",
                    expected_api_rows=1,
                    max_new_pdf_pages=cap,
                    browser_inspector=lambda u: inspect(u, data),
                )
        first = refresh(1)
        self.assertEqual(client.calls, [2])
        self.assertEqual(first["gemini_page_service"]["deferred"], 1)
        self.assertNotEqual(first["chroma"]["status"], "ready")
        done = refresh(1)
        self.assertEqual(client.calls, [2, 3])
        self.assertEqual(done["chroma"]["status"], "ready")
        again = refresh(None)
        self.assertEqual(client.calls, [2, 3])
        self.assertEqual(again["gemini_page_service"]["attempts"], 0)
        self.assertEqual(again["gemini_page_service"]["reused"], 3)
        registry = NoticeRegistry(self.root / "notice_registry.sqlite3")
        self.assertEqual(registry.list_runs()[-1]["status"], "interrupted")
        self.assertEqual(len(list((self.root / "pdfs").rglob("*.pdf"))), 1)

    # 손상되거나 모델이 다른 캐시 제외 검증
    @unittest.skipUnless(available("fitz", "google.genai"), "requires PyMuPDF + google-genai")
    def test_corrupt_or_other_model_cache_not_reused(self):
        data = pdf(2)
        c = Client()
        with patch("notice_pipeline.create_gemini_client", return_value=c):
            for model, expected in [("model-a", 2), ("model-a", 2), ("model-b", 4)]:
                p.parse_pdf_with_gemini(data, "mock", model, self.root)
                self.assertEqual(len(c.calls), expected)
            f = next(self.root.glob("*_model-b_*.json"))
            saved = json.loads(f.read_text(encoding="utf8"))
            saved["pages"]["2"]["page_number"] = 3
            f.write_text(json.dumps(saved), encoding="utf8")
            p.parse_pdf_with_gemini(data, "mock", "model-b", self.root)
            self.assertEqual(c.calls, [1, 2, 1, 2, 2])
            p.parse_pdf_with_gemini(data, "mock", "model-c", self.root, service_state={"limit": 0})
            self.assertEqual(len(c.calls), 5)

    # 화면 첫 실행과 필터 복원 검증
    @unittest.skipUnless(available("streamlit", "streamlit.testing.v1"), "requires Streamlit")
    def test_dashboard_first_open_filter_answer_and_restore(self):
        from streamlit.testing.v1 import AppTest

        # 테스트 환경 시작
        def start():
            a = AppTest.from_file(
                str(ROOT.parent / "06_ui/notice_pipeline_app.py"), default_timeout=30
            ).run()
            self.assertFalse(a.exception)
            return a
        start()
        first = seed(str(self.root))
        a = start()
        a.text_input(key="notice_question").set_value("인천 보증금 1500만원 이하").run()
        self.assertFalse(a.exception)
        self.assertTrue(any("일치 공고 1건" in i.value for i in a.info), [i.value for i in a.info])
        next(b for b in a.button if b.label == "답변 찾기").click().run()
        self.assertFalse(a.exception)
        self.assertTrue(any("조건별 값" in i.value for i in a.info))
        with patch(
            "notice_pipeline.create_gemini_client", side_effect=AssertionError("unexpected cost")
        ):
            next(b for b in a.button if b.label == "선택한 실행을 새 기록으로 복구").click().run()
        self.assertFalse(a.exception)
        self.assertFalse(a.error, [e.value for e in a.error])
        self.assertNotEqual(a.selectbox(key="saved_run_selection").value, first["run_id"])
        a.run()
        self.assertFalse(a.exception)
        self.assertEqual(len(NoticeRegistry(self.root / "notice_registry.sqlite3").list_runs()), 2)

    # 로컬·원격 색인과 재정렬 검증
    @unittest.skipUnless(
        available("chromadb", "fastapi", "httpx"), "requires Chroma, FastAPI and httpx"
    )
    def test_local_and_remote_real_index_staging_and_rerank(self):
        # Native Chroma file handles can outlive the client on Windows.
        # The parent owns the folder, so it deletes it only after child exit.
        child_root = os.environ.get("ZPT_CHROMA_TEST_CHILD")
        if not child_root:
            subprocess.run([sys.executable, "-m", "unittest",
                            "test_runtime_integration.RealLibraries.test_local_and_remote_real_index_staging_and_rerank"],
                           cwd=ROOT, check=True, env={**os.environ,"ZPT_CHROMA_TEST_CHILD":str(self.root)})
            return
        self.root=Path(child_root)
        import chromadb
        from fastapi.testclient import TestClient
        import notice_pipeline_colab_l4 as service
        client = chromadb.PersistentClient(path=str(self.root))
        self.addCleanup(getattr(client, "close", lambda: None))
        did = "sha256:" + "3" * 64
        pages = [
            {
                "document_id": did,
                "pages": [
                    sample_page(),
                    sample_page(2),
                    {"page_number": 3, "text": "단순 모집 정보 일반 항목 " * 1400},
                ],
            }
        ]
        chunks = p._pages_to_index_chunks(pages)[did]
        self.assertGreater(len(chunks), 100)
        option = next(x["metadata"]["option_id"] for x in chunks if x["metadata"].get("option_id"))
        scope = dict(
            pblanc_id="A",
            document_ids=[did],
            document_rules={
                did: dict(allowed_pages=[1], restricted_options=True, option_ids=[option])
            },
        )
        q = "현장 접수 장소는 어디인가요?"
        model = Vectors()
        with patch("notice_pipeline._torch_cuda_available", return_value=False), patch(
            "notice_pipeline._get_embedding_model", return_value=model
        ):
            self.assertEqual(p.build_chroma(pages, str(self.root)), len(chunks))
            self.assertEqual(p.build_chroma(pages, str(self.root)), 0)
            result = p.search_chroma_by_notice(q, str(self.root), [scope], 8)[0]
            self.assertEqual(result["status"], "candidate_chunks_found", result)
            self.assertIn("218호", result["hits"][0]["text"])
            self.assertTrue(all(h["metadata"]["page_number"] == 1 for h in result["hits"]))
            self.assertNotIn("36형", str(result["hits"]))
        col = client.get_or_create_collection("remote_notice")
        with TestClient(service.app) as api, patch.object(
            service, "get_collection", return_value=col
        ), patch.object(service, "get_model", return_value=(model, "cpu")):

            # 시험용 서버에 요청 전송
            def post(url, headers, json, timeout):
                return api.post(url.removeprefix("https://local.test"), headers=headers, json=json)
            with patch("requests.post", side_effect=post):
                self.assertEqual(
                    p.index_remote_colab(pages, "https://local.test", "offline-test"), len(chunks)
                )
                self.assertEqual(
                    p.index_remote_colab(pages, "https://local.test", "offline-test"), 0
                )
                self.assertEqual(col.count(), len(chunks))
                bad = {
                    "document_id": did,
                    "generation_id": "interrupted",
                    "chunks": chunks[:1],
                    "expected_chunk_count": len(chunks),
                    "finalize_document": True,
                }
                r = api.post(
                    "/v1/documents/index",
                    headers={"Authorization": "Bearer offline-test"},
                    json=bad,
                )
                self.assertEqual(r.status_code, 409, r.text)
                remote = p.search_remote_colab_by_notice(
                    q, "https://local.test", "offline-test", [scope], 8
                )[0]
                self.assertIn("218호", remote["hits"][0]["text"])
                self.assertEqual(len(remote["hits"]), len(result["hits"]))
                self.assertNotIn("36형", str(remote["hits"]))
                new = [{"document_id": did, "pages": [sample_page()]}]
                n = p.index_remote_colab(new, "https://local.test", "offline-test")
                self.assertEqual(col.count(), n)

    # 실제 SDK의 PDF 전송 형식과 잘못된 응답 처리 검증
    @unittest.skipUnless(available("fitz", "google.genai", "httpx"), "requires PDF + Google SDK")
    def test_real_sdk_serializes_pdf_and_stops_on_malformed_responses(self):
        from google import genai
        from google.genai import types
        import httpx
        seen = []

        # 테스트 응답 구성
        def response(request):
            body = json.loads(request.content)
            self.assertEqual(
                body["contents"][0]["parts"][0]["inlineData"]["mimeType"], "application/pdf"
            )
            self.assertIn("responseSchema", body["generationConfig"])
            seen.append(request.url.path)
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "not JSON"}], "role": "model"},
                            "finishReason": "STOP",
                        }
                    ]
                },
            )
        client = genai.Client(
            api_key="offline",
            http_options=types.HttpOptions(
                client_args={"transport": httpx.MockTransport(response)}
            ),
        )
        state = {}
        with patch("notice_pipeline.create_gemini_client", return_value=client):
            pages, failures = p.parse_pdf_with_gemini(
                pdf(4), "offline", cache_dir=self.root, service_state=state
            )
        self.assertEqual(len(seen), 2)
        self.assertFalse(pages)
        self.assertEqual(len(failures), 4)
        self.assertTrue(state["blocked"])

    # 데모 및 빈 결과 표시 검증
    @unittest.skipUnless(available("pymupdf", "streamlit"), "requires PyMuPDF and Streamlit")
    def test_demo_and_zero_match(self):
        import demo
        from streamlit.testing.v1 import AppTest
        result = demo.prepare(self.root)
        self.assertEqual(result["totals"]["confirmed_search_rows"], 2)
        with patch.dict(os.environ, {"NOTICE_DEMO": "1"}):
            app = AppTest.from_file(
                str(ROOT.parent / "06_ui/notice_pipeline_app.py"), default_timeout=25
            ).run()
            for extra, n in [("", 1), (" 보증금 1500만원 이하", 0)]:
                app.text_input(key="notice_question").set_value(
                    "경기 의왕시 월세 30만원 이하" + extra
                ).run()
                self.assertFalse(app.exception)
                self.assertTrue(any(f"일치 공고 {n}건" in x.value for x in app.info))
            self.assertTrue(
                next(
                    b for b in app.button if b.label == "전체 페이지 조회 후 문서 업데이트"
                ).disabled
            )
if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--crash":
        run_crash(sys.argv[2])
    else:
        unittest.main()
