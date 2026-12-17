# 이 파일의 테스트는 start.py test로 실행합니다.
"""외부 서비스 호출 없이 동작을 확인하는 자동 검사입니다."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from notice_browser import (
    _api_call,
    _correction_candidates,
    _correction_classification_status,
    _mark_existing_correction_pages,
)
class BrowserInventoryTests(unittest.TestCase):

    # 페이지와 API 문맥이 일치할 때만 재사용 검증
    def test_page_reuse_requires_matching_inventory_and_api_context(self):
        from notice_browser import (
            _try_reuse_previous_page_result,
            _inventory_fingerprint,
            _api_context_fingerprint,
            PAGE_CACHE_VERSION,
        )
        url = "https://example.test/notice"
        snapshot = {"url": url, "title": "공고", "page_text": "원래 내용", "links": []}
        api_hash = _api_context_fingerprint([{"pblancId": "1"}])
        previous = {
            "page_cache": {
                "version": PAGE_CACHE_VERSION,
                "reusable": True,
                "model": "m",
                "api_context_sha256": api_hash,
                "pages": [{"url": url, "fingerprint": _inventory_fingerprint(snapshot)}],
                "result": {"input_url": url, "attachments": [], "notice_pdf_candidates": []},
            }
        }

        # 재사용 판정 시도
        def attempt(current, context_hash=api_hash):
            return _try_reuse_previous_page_result(
                url,
                "m",
                context_hash,
                previous,
                SimpleNamespace(url=url),
                SimpleNamespace(status=200),
                current,
                None,
                {},
                lambda *a, **k: None,
            )
        result, reason = attempt(snapshot)
        self.assertIsNotNone(result)
        self.assertTrue(result["cache_reuse"]["gemini_calls_skipped"])
        self.assertIsNone(attempt({**snapshot, "page_text": "정정 내용"})[0])
        self.assertIsNone(attempt(snapshot, "different")[0])

    # 서버 파일 변경 시 재사용 중단 검증
    def test_changed_pdf_validator_invalidates_reuse(self):
        from notice_browser import _cached_pdf_validators_unchanged
        cached = {"file_url": "https://example.test/a.pdf", "evidence": {"response_etag": '"old"'}}
        response = SimpleNamespace(status_code=200, ok=True, headers={"ETag": '"new"'})
        with patch("requests.head", return_value=response):
            self.assertFalse(_cached_pdf_validators_unchanged(cached))

    # 잘못된 첨부 주소 제외 검증
    def test_invalid_api_file_urls_are_skipped(self):
        from notice_pipeline import api_direct_files, api_urls
        notice = {
            "rows": [
                {"url": "http://[broken", "fileUrl": "http://[broken"},
                {
                    "url": "https://example.test/notice",
                    "fileUrl": "https://example.test/notice.pdf",
                },
            ]
        }
        self.assertEqual(len(api_urls(notice)), 1)
        self.assertEqual(len(api_direct_files(notice)), 1)

    # 화면 조작별 사용량 전달 검증
    def test_computer_use_usage_is_emitted_immediately_after_each_response(self):
        class FakeResponse:
            ok = True

            # 모의 JSON 응답 반환
            def json(self):
                return {
                    "id": "interaction-1",
                    "status": "completed",
                    "usage": {"total_input_tokens": 12, "total_output_tokens": 5},
                }
        events = []
        callbacks = []
        with patch("requests.post", return_value=FakeResponse()):
            result = _api_call(
                "fake-key",
                {"model": "gemini-3.5-flash-lite"},
                usage_events=events,
                operation="computer_use_page_inspection",
                usage_callback=callbacks.append,
            )
        self.assertEqual(result["id"], "interaction-1")
        self.assertEqual(len(events), 1)
        self.assertEqual(callbacks, events)
        self.assertEqual(events[0]["request_id"], "interaction-1")
        self.assertEqual(events[0]["usage"]["total_input_tokens"], 12)

    # 기록 실패 시 브라우저 결과 보존 검증
    def test_usage_log_callback_failure_does_not_abort_successful_browser_response(self):
        class FakeResponse:
            ok = True

            # 모의 JSON 응답 반환
            def json(self):
                return {"id": "interaction-2", "status": "completed", "usage": {"total_tokens": 2}}
        events = []

        # 기록 실패 상황 재현
        def broken_callback(_event):
            raise OSError("mock sqlite temporarily unavailable")
        with patch("requests.post", return_value=FakeResponse()):
            result = _api_call(
                "fake-key",
                {"model": "gemini-3.5-flash-lite"},
                usage_events=events,
                usage_callback=broken_callback,
            )
        self.assertEqual(result["status"], "completed")
        self.assertIn("mock sqlite temporarily unavailable", events[0]["usage_callback_error"])

    # 정정 없음 판정 근거 검증
    def test_explicit_no_correction_verdict_is_checked_when_no_signals_remain(self):
        status, reasons = _correction_classification_status(
            {"decision": "no_correction_found", "uncertainty": ""}, [], [], []
        )
        self.assertEqual(status, "checked")
        self.assertEqual(reasons, [])

    # 화면의 정정 단서 누락 방지 검증
    def test_visible_revision_hint_cannot_be_silently_ignored(self):
        candidates = [
            {
                "source_page": "https://example.test/notice",
                "url": "https://example.test/revision",
                "label": "모집공고 정정 안내",
                "context_text": "공고 변경 사항",
            }
        ]
        status, reasons = _correction_classification_status(
            {"decision": "no_correction_found", "uncertainty": ""}, candidates, [], []
        )
        self.assertEqual(status, "unconfirmed")
        self.assertIn("visible_revision_hint_not_confirmed", reasons)

    # 실제 링크와 정정 후보 대조 검증
    def test_correction_verdict_requires_an_exact_observed_link(self):
        status, reasons = _correction_classification_status(
            {"decision": "correction_found", "uncertainty": ""}, [], [], []
        )
        self.assertEqual(status, "unconfirmed")
        self.assertIn("gemini_claimed_correction_without_a_confirmed_observed_link", reasons)

    # 모호한 선택의 확정 방지 검증
    def test_uncertain_or_unmatched_selection_stays_unconfirmed(self):
        status, reasons = _correction_classification_status(
            {"decision": "uncertain", "uncertainty": "링크 관계가 불명확"},
            [],
            [],
            [{"url": "https://example.test/not-observed"}],
        )
        self.assertEqual(status, "unconfirmed")
        self.assertIn("gemini_did_not_return_a_confident_correction_verdict", reasons)
        self.assertIn("gemini_reported_correction_uncertainty", reasons)
        self.assertIn("gemini_selected_unobserved_correction_link", reasons)

    # 다양한 정정 버튼 문구 검증
    def test_correction_candidates_do_not_require_fixed_korean_button_words(self):
        page = {
            "url": "https://example.test/notice",
            "links": [
                {
                    "url": "https://example.test/detail?id=2",
                    "label": "추가 안내",
                    "context_text": "2026년 모집 내용 안내",
                    "visible": True,
                },
                {
                    "url": "https://files.example.test/notice.pdf",
                    "label": "모집 PDF",
                    "context_text": "공고 파일",
                    "visible": True,
                },
            ],
            "correction_controls": [],
        }
        candidates = _correction_candidates({page["url"]: page})
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["url"], "https://example.test/detail?id=2")

    # 열린 정정 페이지 식별 검증
    def test_already_open_confirmed_page_is_marked_as_correction(self):
        page_by_url = {
            "https://example.test/notice": {
                "url": "https://example.test/notice",
                "source_type": "original",
            },
            "https://example.test/revision#top": {
                "url": "https://example.test/revision#top",
                "source_type": "observed",
            },
        }
        opened = _mark_existing_correction_pages(
            page_by_url,
            [
                {
                    "source_page": "https://example.test/notice",
                    "url": "https://example.test/revision",
                    "label": "상세 안내",
                    "reason": "same notice revision",
                }
            ],
            "https://example.test/notice",
        )
        self.assertEqual(opened, ["https://example.test/revision#top"])
        self.assertEqual(page_by_url[opened[0]]["source_type"], "correction")

    # 자기 링크의 정정 오인 방지 검증
    def test_self_link_does_not_turn_original_page_into_correction(self):
        page_by_url = {
            "https://example.test/notice": {
                "url": "https://example.test/notice",
                "source_type": "original",
            }
        }
        opened = _mark_existing_correction_pages(
            page_by_url,
            [
                {
                    "source_page": "https://example.test/notice",
                    "url": "https://example.test/notice",
                    "label": "이 페이지",
                    "reason": "same url",
                }
            ],
            "https://example.test/notice",
        )
        self.assertEqual(opened, [])
        self.assertEqual(page_by_url["https://example.test/notice"]["source_type"], "original")

    # 파일명 선택과 정정 표기 검증
    def test_filename_selection_and_revision_convention(self):
        from notice_browser import _dom_pdf_selections, is_revision_notice_filename
        page = {
            "url": "https://example.test/notice",
            "source_type": "original",
            "pdf_filename_links": [
                {
                    "file_name": "모집공고.pdf",
                    "url": "https://example.test/a.pdf",
                    "anchor_index": 1,
                },
                {
                    "file_name": "모집공고(정정).pdf",
                    "url": "https://example.test/b.pdf",
                    "anchor_index": 2,
                },
                {"file_name": "신청서.pdf", "url": "https://example.test/c.pdf", "anchor_index": 3},
            ],
        }
        selected = _dom_pdf_selections([page], [])
        self.assertEqual(
            [x["candidate_role"] for x in selected], ["main_notice", "correction_notice"]
        )
        self.assertTrue(is_revision_notice_filename("모집공고(수정).pdf"))
        self.assertFalse(is_revision_notice_filename("정정대비표.pdf"))
        self.assertFalse(is_revision_notice_filename("신청서.pdf"))
if __name__ == "__main__":
    unittest.main()
