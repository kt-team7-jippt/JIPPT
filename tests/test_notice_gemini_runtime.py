# 이 파일의 테스트는 start.py test로 실행합니다.
import json
import sys
import tempfile
import types
import unittest
import hashlib
from pathlib import Path
from unittest.mock import patch, Mock
from notice_gemini_runtime import record_service_failure, service_error_kind
from notice_pipeline import parse_pdf_with_gemini
from notice_registry import VerifiedAttachmentCache
class GeminiRuntimeTests(unittest.TestCase):

    # 첨부 사용 시 해시 확인 검증
    def test_attachment_hashes_are_checked_only_when_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notice.pdf"
            path.write_bytes(b"original")
            entries = {
                "one": {"file_path": str(path), "sha256": hashlib.sha256(b"original").hexdigest()},
                "missing": {"file_path": str(path.with_name("missing.pdf")), "sha256": "x"},
            }
            cache = VerifiedAttachmentCache(entries)
            self.assertEqual(cache._verified, {})
            self.assertEqual(cache.get("one"), entries["one"])
            self.assertNotIn("missing", cache._verified)
            self.assertIsNone(cache.get("missing"))
            path.write_bytes(b"changed")
            self.assertIsNone(VerifiedAttachmentCache(entries).get("one"))

    # 서비스 오류와 개별 파일 오류 구분 검증
    def test_service_errors_stop_but_local_errors_do_not(self):
        state = {}
        self.assertFalse(record_service_failure(state, RuntimeError("HTTP 503")))
        self.assertTrue(record_service_failure(state, TimeoutError("timed out")))
        self.assertEqual(service_error_kind(RuntimeError("HTTP 403")), "permanent")
        self.assertTrue(record_service_failure({}, RuntimeError("HTTP 403")))
        self.assertIsNone(service_error_kind(OSError("disk full")))

    # 중간 결과 보존 및 장애 시 후속 처리 중단 검증
    def test_partial_pages_survive_and_outage_blocks_next_document(self):
        class PDF:
            page_count = 4

            # 문서에 페이지 추가 모의 실행
            def insert_pdf(self, *args, **kwargs):
                pass

            # PDF 바이트 반환
            def tobytes(self):
                return b"single"

            # 자원 종료 동작 재현
            def close(self):
                pass
        fitz = types.SimpleNamespace(open=lambda **kwargs: PDF() if kwargs else PDF())
        # 한 페이지를 저장할 때 인자 없이 문서를 여는 경우도 재현합니다.
        gen_types = types.SimpleNamespace(
            Part=types.SimpleNamespace(from_bytes=lambda **kw: kw),
            GenerateContentConfig=lambda **kw: kw,
        )
        google_genai = types.ModuleType("google.genai")
        google_genai.types = gen_types
        google = types.ModuleType("google")
        google.genai = google_genai
        client = Mock()
        client.models.generate_content.side_effect = [
            types.SimpleNamespace(text=json.dumps({"elements": []})),
            RuntimeError("HTTP 503"),
            TimeoutError("timed out"),
        ]
        state = {}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            sys.modules, {"fitz": fitz, "google": google, "google.genai": google_genai}
        ), patch("notice_pipeline.create_gemini_client", return_value=client), patch(
            "notice_pipeline.time.sleep"
        ):
            pages, failures = parse_pdf_with_gemini(
                b"doc1", "fake", cache_dir=tmp, service_state=state
            )
            other, skipped = parse_pdf_with_gemini(
                b"doc2", "fake", cache_dir=tmp, service_state=state
            )
        self.assertEqual([p["page_number"] for p in pages], [1])
        self.assertTrue(state["blocked"])
        self.assertEqual(client.models.generate_content.call_count, 3)
        self.assertEqual(len(failures), 3)
        self.assertEqual(other, [])
        self.assertEqual(len(skipped), 4)
if __name__ == "__main__":
    unittest.main()
