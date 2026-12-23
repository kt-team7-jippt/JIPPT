# 이 파일의 테스트는 start.py test로 실행합니다.
"""외부 서비스 호출 없이 동작을 확인하는 자동 검사입니다."""
from __future__ import annotations
from datetime import datetime
import tempfile
import json
import base64
import ast
import unittest
from pathlib import Path
from unittest.mock import patch
import test_notice_pipeline_mock as fixture
import notice_pipeline as pipeline
from notice_registry import NoticeRegistry
from notice_query import (
    parse_question,
    merge_filters,
    application_status,
    KST,
    evaluate_query_offer,
    structured_answers,
)
from notice_review import parse_pages, save_review
from notice_citations import verified_answer, parse_selection
from notice_retrieval import split_passage, allowed_hit, application_priority, CHUNK_VERSION
URL = "https://example.test/fixture"
ROWS = [
    {
        "pblancId": "TEST-1",
        "pblancNm": "테스트 공고",
        "url": URL,
        "brtcNm": "인천광역시",
        "signguNm": "남동구",
    }
]

# 예시 페이지 생성
def sample_page(page=1):

    # 예시 근거 항목 작성
    def fact(key, value, unit=None):
        return {
            "field_name": key,
            "value": value,
            "unit": unit,
            "condition": None,
            "subject": None,
            "confidence_status": "explicit",
        }
    return fixture.make_page(
        page,
        elements=[
            {
                "element_id": "e1",
                "type": "table",
                "options": [
                    {
                        "label": name,
                        "facts": [
                            fact("housing_type", name),
                            fact("deposit", deposit, "만원"),
                            fact("monthly_rent", rent, "만원"),
                        ],
                    }
                    for name, deposit, rent in [("26형", "1000", "35"), ("36형", "2000", "20")]
                ],
            },
            {
                "element_id": "e2",
                "type": "paragraph",
                "title": "공고 공통",
                "content": "현장 신청 장소: 2층 218호 고객상담실",
            },
            {"element_id": "e3", "type": "paragraph", "content": "서류 제출은 우편으로 접수"},
        ],
    )

# 테스트 DB에 자료 입력
def seed(path, status="checked", labels=("one",), recovery=None):
    t = fixture.PipelineMockTests()
    t.setUp()
    t.page = [sample_page()]

    # 브라우저 조사 결과 모의 생성
    def inspect(url):
        return {
            "input_url": url,
            "correction_check_status": status,
            "attachments": [
                fixture.attachment(
                    "https://files.test/" + label + ".pdf",
                    fixture.mock_pdf(label),
                    url,
                    file_name=label + ".pdf",
                )
                for label in labels
            ],
        }
    return t.run_pipeline(
        ROWS,
        path,
        use_pdf_led_search=True,
        expected_api_rows=1,
        browser_inspector=inspect,
        recovery_run_id=recovery,
    )
class Combined(unittest.TestCase):

    # 각 테스트의 독립 실행 환경 준비
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.db = NoticeRegistry(Path(self.root) / "notice_registry.sqlite3")

    # 검색과 금액 경계 검증
    def test_filter_with_rag_and_price_boundaries(self):
        plan = parse_question(
            "경기 수원시 보증금 1억 2천만원 미만 월세 30만원 이하 공고의 신청 방법을 알려줘"
        )
        self.assertEqual(plan.route, "rag")
        self.assertEqual(plan.filters["signguNm"], "수원시")
        self.assertEqual(plan.filters["max_deposit_manwon"], 11999.9999)
        self.assertEqual(
            merge_filters({"max_monthly_rent_manwon": 25}, plan)["max_monthly_rent_manwon"], 25
        )
        self.assertEqual(parse_question("보증금과 월세가 얼마지?").fields, ("rentGtn", "mtRntchrg"))
        for q in ["보증금 전환 절차는?", "공급호수는?", "공고일은?", "신청 서류는?"]:
            self.assertEqual(parse_question(q).route, "rag")
        for q in [
            "경기 수원시 월세 20 이하",
            "서울 부산",
            "보증금 500만원 이하 또는 월세 30만원 이하",
            "중구",
        ]:
            with self.subTest(q=q), self.assertRaises(ValueError):
                parse_question(q)
        with self.assertRaises(ValueError):
            merge_filters({"brtcNm": "서울특별시"}, plan)

    # 서로 다른 선택지의 혼합 방지 검증
    def test_no_cross_option_and_visible_reasons(self):
        run = seed(self.root)["run_id"]
        offers = self.db.canonical_offers_for_run(run, False)
        self.assertEqual(len(offers), 2)
        for o in offers:
            self.assertEqual(
                evaluate_query_offer(
                    o, parse_question("인천 보증금 1500만원 이하 월세 25만원 이하").filters
                )[0],
                "no_match",
            )
            scopes = self.db.current_documents_by_notice_for_offers(run, [o["offer_id"]])
            scope = scopes[0]
            did = scope["document_ids"][0]
            chunks = pipeline._pages_to_index_chunks(
                [{"document_id": did, "pages": [sample_page()]}]
            )[did]
            texts = [
                x["text"]
                for x in chunks
                if allowed_hit(x["metadata"], [did], scope["document_rules"])
            ]
            self.assertIn(o["option_label"], str(texts))
            self.assertNotIn("26형" if o["option_label"] == "36형" else "36형", str(texts))
            self.assertIn("218호", str(texts))
            self.assertFalse(self.db.current_document_ids_for_offers(run, [o["offer_id"]]))
        self.assertEqual(len(structured_answers(offers, ("rentGtn", "mtRntchrg"))), 4)

    # 검토용 후보의 노출 범위 검증
    def test_provisional_visible_only_for_review(self):
        result = seed(self.root, "unconfirmed")
        run = result["run_id"]
        self.assertNotEqual(result["chroma"]["status"], "ready")
        offers = self.db.canonical_offers_for_run(run, False)
        self.assertTrue(offers)
        for o in offers:
            self.assertEqual(evaluate_query_offer(o, {"brtcNm": "인천광역시"})[0], "possible")
            self.assertFalse(
                self.db.current_documents_by_notice_for_offers(run, [o["offer_id"]])[0][
                    "document_ids"
                ]
            )

    # 부분 복원·취소·초기화와 변경 검증
    def test_manual_partial_recovery_cancel_reset_and_change(self):
        labels = ("one", "two")
        first = seed(self.root, labels=labels)["run_id"]
        specs = {x["sha256"]: "1" for x in self.db.mappings_for_run(first)}
        save_review(self.db, first, "TEST-1", "partial", specs, "두 PDF 1쪽 확인")
        second = seed(self.root, labels=labels, recovery=first)
        self.assertTrue(second["manual_reviews"]["TEST-1"]["applied"])
        run = second["run_id"]
        offers = self.db.canonical_offers_for_run(run, False)
        scopes = self.db.current_documents_by_notice_for_offers(run, [offers[0]["offer_id"]])
        self.assertEqual(len(scopes[0]["document_rules"]), 2)
        self.assertTrue(
            all(v["allowed_pages"] == [1] for v in scopes[0]["document_rules"].values())
        )
        changed = seed(self.root, labels=("three",))
        self.assertFalse(changed["manual_reviews"]["TEST-1"]["applied"])
        self.assertNotEqual(changed["chroma"]["status"], "ready")
        save_review(self.db, first, "TEST-1", "cancel", {}, "취소 확인")
        self.assertEqual(seed(self.root, labels=labels)["canonical_offers"]["total"], 0)
        save_review(self.db, first, "TEST-1", "reset", {}, "재확인")
        self.assertTrue(seed(self.root, labels=labels)["canonical_offers"]["ready_for_filter"])
        self.assertEqual(self.db.canonical_offers_for_run(run, False), offers)

    # 검토 페이지 범위 검증
    def test_review_page_bounds(self):
        self.assertEqual(parse_pages("1,3-5,4", 5), [1, 3, 4, 5])
        for spec in ["0", "1-999999", "3-2", "-1", "1,,3"]:
            with self.assertRaises(ValueError):
                parse_pages(spec, 5)

    # 한국 시각 경계와 날짜 충돌 검증
    def test_dates_kst_boundary_and_conflicts(self):

        # 검사할 값 준비
        def value(key, raw):
            return {"field_name": key, "raw_value": raw, "validation_status": "verified"}
        now = datetime(2026, 4, 5, 14, 0, tzinfo=KST)
        for end, expected in [
            ("20260405", "시각 확인 필요"),
            ("2026-04-05T05:00:00Z", "마감"),
            ("2026-04-05 18:00", "접수 중"),
            ("2026-04-04", "마감"),
            ("미정", "기간 확인 필요"),
        ]:
            self.assertEqual(
                application_status(
                    {"fields": [value("beginDe", "20260401"), value("endDe", end)]}, now
                ),
                expected,
            )

    # 잘못된 공고·출처·인용 거부 검증
    def test_citations_reject_wrong_pid_source_quote_and_empty(self):
        ex = [
            dict(
                pblanc_id="A",
                document_id="sha256:doc",
                text="신청 장소는 218호",
                page_number=10,
                file_name="예시.pdf",
            )
        ]
        coverage = [dict(pblanc_id=k, status="candidate_chunks_found") for k in ["A", "B"]]
        item = dict(pblanc_id="A", quote="장소는 218호", evidence_id="P1")
        for bad in [
            dict(item, pblanc_id="B"),
            dict(item, quote="장소는 219호"),
            dict(item, evidence_id="P2"),
            {},
            ["x"],
        ]:
            self.assertFalse(verified_answer([bad], ex, coverage)["citations"])
        self.assertEqual(parse_selection("설명"), [])
        result = verified_answer([item, item], ex, coverage)
        self.assertEqual(len(result["citations"]), 1)
        self.assertIn("10쪽", result["answer"])
        self.assertIn("확인하지 못했습니다", result["answer"])

    # 노트북과 도우미 원본 일치 검증
    def test_notebook_helpers_identical(self):
        root = Path(__file__).resolve().parents[1]
        nb = json.loads((root / "05_qwen_colab/main.ipynb").read_text(encoding="utf8"))
        cell = next(
            "".join(c["source"]) for c in nb["cells"] if "HELPERS_BASE64 =" in "".join(c["source"])
        )
        info = ast.literal_eval(
            next(
                s.split(" = ", 1)[1] for s in cell.splitlines() if s.startswith("HELPERS_BASE64 =")
            )
        )
        for name in ("notice_retrieval.py", "notice_citations.py"):
            self.assertEqual(base64.b64decode(info[name]), (root / "04_search" / name).read_bytes())
        other = json.loads(
            (root / "05_qwen_colab/single_url_pdf_test.ipynb").read_text(encoding="utf8")
        )
        scripts = ast.literal_eval(
            next(
                line.split(" = ", 1)[1]
                for cell in other["cells"]
                for line in cell["source"]
                if line.startswith("BROWSER_BASE64 = ")
            )
        )
        for name in ("notice_browser.py", "notice_versions.py"):
            self.assertEqual(
                base64.b64decode(scripts[name]), (root / "01_collection" / name).read_bytes()
            )

    # 재정렬과 청크 분할 검증
    def test_rerank_and_fragmentation(self):
        self.assertLess(application_priority("서류 제출은 온라인 접수", wants_venue=True), 0)
        self.assertGreater(
            application_priority("현장 신청 장소: 218호 고객상담실", wants_venue=True), 3
        )
        parts = split_passage("[지원 조건] " + "가나다라" * 450 + "마지막")
        self.assertTrue(parts[-1].endswith("마지막"))
        self.assertTrue(all(len(p) <= 124 for p in parts))

    # 공유 주소 복원 시 양쪽 연결 보존 검증
    def test_shared_url_recovery_keeps_both_links(self):
        t = fixture.PipelineMockTests()
        t.setUp()
        rows = ROWS + [dict(ROWS[0], pblancId="TEST-2")]
        first = t.run_pipeline(
            rows,
            self.root,
            use_pdf_led_search=True,
            browser_inspector=lambda u: {
                "input_url": u,
                "correction_check_status": "checked",
                "attachments": [
                    fixture.attachment("https://files.test/1.pdf", fixture.mock_pdf(), u)
                ],
            },
        )
        saved = t.run_pipeline(
            rows, self.root, use_pdf_led_search=True, recovery_run_id=first["run_id"]
        )
        self.assertEqual({m["pblancId"] for m in saved["mappings"]}, {"TEST-1", "TEST-2"})
        self.assertEqual(len(saved["documents"]), 1)
        self.assertFalse(saved["totals"]["confirmed_search_rows"])

    # LH 취소와 버전 충돌 검증
    def test_lh_ordinary_cancellation_and_version_mismatch(self):
        from notice_versions import read_lh_version, check_lh_versions
        link = "https://apply.lh.or.kr/lhapply/selectWrtancInfo.do?panId=200"

        # 버전 정보 구성
        def version(own, current, kind, latest, root=""):
            script = (
                f"var panId = '{own}';var currPanId = '{current}';"
                f"var panKdCd = '{kind}';var currPanKdCd = '{latest}';var sOtxtPanId='{root}';"
            )
            return read_lh_version(link.replace("200", own), [script])
        original = version("200", "100", "01", "02")
        final = version("100", "100", "02", "02", "200")
        self.assertEqual(check_lh_versions([version("200", "", "01", "")], set()), "ordinary")
        self.assertEqual(check_lh_versions([original, final], {final["url"]}), "consistent")
        self.assertEqual(check_lh_versions([original], {link}), "target_missing_or_conflicting")
        self.assertEqual(
            check_lh_versions([original, dict(final, original="300")], {final["url"]}),
            "metadata_conflict",
        )
        self.assertEqual(check_lh_versions([version("200", "100", "01", "03")], set()), "cancelled")
        t = fixture.PipelineMockTests()
        t.setUp()
        with patch("notice_pipeline.parse_pdf_with_gemini") as parse:
            r = t.run_pipeline(
                [dict(ROWS[0], sttusNm="취소공고")],
                self.root,
                use_pdf_led_search=True,
                gemini_api_key="mock",
                browser_inspector=lambda u: {
                    "input_url": u,
                    "attachments": [
                        fixture.attachment("https://files.test/1.pdf", fixture.mock_pdf(), u)
                    ],
                },
            )
        parse.assert_not_called()
        self.assertEqual(r["canonical_offers"]["total"], 0)
        self.assertEqual(r["mappings"][0]["current_status"], "historical")

    # 마감일과 기간 겹침 구분 검증
    def test_date_deadline_is_not_overlap(self):
        p = parse_question("2026년 12월 16일까지 마감하는 공고의 신청 방법을 알려줘")
        self.assertEqual(p.filters["deadline_to"], "2026-12-16")
        for value, status in [
            ("20261216", "match"),
            ("2026-12-17", "no_match"),
            ("미정", "possible"),
        ]:
            offer = {
                "fields": [
                    {"field_name": "endDe", "raw_value": value, "validation_status": "verified"}
                ],
                "search_eligible": True,
            }
            self.assertEqual(evaluate_query_offer(offer, p.filters)[0], status)

    # SQLite 캐시와 감사 기록 보호 검증
    def test_deep_sqlite_cache_and_audit_protection(self):
        r = seed(self.root)
        digest = r["documents"][0]["sha256"]
        good = sample_page()
        invalid = sample_page(2)
        invalid["elements"][0]["options"][0]["facts"] = [None]
        for page in (good, invalid):
            self.db.save_parsed_page(
                digest,
                page["page_number"],
                "gemini_structured_page_v1",
                "test",
                "fp",
                "parsed",
                page,
            )
        self.assertEqual(
            self.db.cached_pages(digest, "gemini_structured_page_v1", "test", "fp"), {1: good}
        )
        before = self.db.reconciliations_for_run(r["run_id"])
        records = self.db.metadata_candidates_for_run(r["run_id"])
        self.assertTrue(records)
        self.db.replace_pdf_facts(digest, [fixture.make_page()])
        self.assertEqual(before, self.db.reconciliations_for_run(r["run_id"]))
        after = self.db.metadata_candidates_for_run(r["run_id"])
        self.assertEqual({x["candidate_id"] for x in records}, {x["candidate_id"] for x in after})
        entry = dict(model="mock", operation="pdf_page_parse", recorded_at="same", input_tokens=1)
        self.assertNotEqual(
            self.db.save_gemini_usage(r["run_id"], entry),
            self.db.save_gemini_usage(r["run_id"], entry),
        )

    # 미검증 원격 답변 차단 검증
    def test_no_unverified_remote_prose(self):
        with patch("requests.post") as post:
            hits = [
                dict(
                    text="공고 원문", pblanc_id="A", metadata=dict(document_id="doc", page_number=2)
                )
            ]
            coverage = [dict(pblanc_id="A", status="candidate_chunks_found")]
            post.return_value.json.return_value = {
                "answer": "가짜 금액 500만원",
                "items": [{"evidence_id": "P7"}],
            }
            result = pipeline.answer_remote_colab(
                "신청 장소", "https://local.test", "mock", hits, coverage
            )
            self.assertFalse(result["citations"])
            self.assertNotIn("500만원", result["answer"])
            post.reset_mock()
            pipeline.answer_remote_colab("신청 장소", "https://local.test", "mock", [], coverage)
            post.assert_not_called()
